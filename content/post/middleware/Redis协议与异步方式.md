+++
date = '2026-12-22T21:38:00+08:00'
draft = false
title = 'Redis 协议与异步方式：从 RESP 字节流到 Reactor + hiredis'
summary = '把 RESP 拆到字节级，再顺着 pipeline、发布订阅、事务与 Lua 一路走到 Reactor + hiredis 异步适配：8 个可运行程序，实测 1000 次 INCR 的 77ms 与 2ms，讲清「原子」「不丢」「不阻塞」各自的边界'
weight = 2
+++

## 引子：1000 次 INCR，77ms 与 2ms 的差距在哪

在服务器上用三个程序各跑 1000 次 `INCR`（Redis 6.2.23，本机回环，单线程，均先 `AUTH`）：

```text
[sync]     1000 次 INCR 耗时 80 ms，最后值 = 1000
[pipeline] 1000 次 INCR 耗时 2 ms，最后值 = 1000
[async]    1000 次 INCR 耗时 2 ms，最后值 = 1000
```

三轮分别是 73–84ms、2ms、2–3ms。Redis 执行 1000 次 INCR 本身不到 1ms，差出来的 70 多毫秒全花在“发一条、等一条”的往返上。

笔记里给过一组数字：同步 305ms、异步 14ms、约 20 倍。数字对得上，但归因要小心：**快 20 倍的不是“异步”，而是“把 1000 次 RTT 压成 1 次”**。上面 pipeline 和异步跑出了同样的 2ms，就是证据。

这篇文章沿着一条命令的路径往下走：线缆上是什么字节（RESP）→ 怎么一次发多条（pipeline）→ 服务端怎么主动推（Pub/Sub）→ 怎么让一组命令不被打断（事务与 Lua）→ 客户端怎么不阻塞线程地收发（Reactor + hiredis）。每个结论都在服务器上跑过，代码在 `/root/study/middleware/redis`。

![Redis 协议与异步方式总览](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213243603.png)

## 一、线缆上到底跑的是什么：RESP

这一章只回答一个问题：客户端说“SET foo bar”，网卡上发出去的到底是什么。

### 1.1 请求：数组套批量字符串

用 Python 原始 socket 连上 Redis（先 AUTH），发一条 `SET foo bar`，实际写出的是：

```text
*3\r\n$3\r\nSET\r\n$3\r\nfoo\r\n$3\r\nbar\r\n
```

拆开看只有两条规则：

- `*3\r\n`：后面跟 3 个元素，是一个数组；
- 每个元素是 `$长度\r\n内容\r\n`，长度是字节数，不是字符数。

所以一个命令就是一个“字符串数组”，第一个元素是命令名，后面是参数。笔记里没提请求格式，只列了回复类型；其实客户端发出去的每一条命令都长这样。

Redis 还支持内联命令：直接发 `PING\r\n` 也能得到 `+PONG\r\n`，用 `nc` 或 telnet 手工调试时很方便。但正规客户端一律用数组形式，因为内联形式没法表达二进制参数。

### 1.2 五种回复类型（RESP2）

| 前缀 | 类型 | 实测例子 | 说明 |
|---|---|---|---|
| `+` | 简单字符串 | `+OK\r\n`、`+PONG\r\n` | 不能包含 CRLF |
| `-` | 错误 | `-WRONGTYPE Operation against ...\r\n` | 客户端应当作异常处理 |
| `:` | 整数 | `:1\r\n`、`:0\r\n` | 64 位有符号整数 |
| `$` | 批量字符串 | `$3\r\nbar\r\n` | `$-1\r\n` 是 nil，`$0\r\n\r\n` 是空串 |
| `*` | 数组 | `*2\r\n$3\r\nbar\r\n$-1\r\n` | `*0\r\n` 空数组；元素可以是任意类型 |

有两个最容易混的点，实测一遍就清楚了：

- `GET nope` 返回 `$-1\r\n`（nil），`GET empty` 返回 `$0\r\n\r\n`（长度 0 的空串）——**nil 和空串是两回事**；
- `MGET foo nope` 返回 `*2\r\n$3\r\nbar\r\n$-1\r\n`——数组里可以混着 nil，客户端解析时每个元素都要单独判断类型。

![RESP 请求与五种回复](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213253935.png)

### 1.3 分帧：长度前缀把粘包和半包一起解决了

TCP 是字节流，没有“消息边界”。很多协议要自己找分隔符，RESP 不用：**每个值都自带长度，按长度读就不会错**。

三条 `PING` 一次 `send` 出去，一次 `recv` 读回来的是：

```text
+PONG\r\n+PONG\r\n+PONG\r\n
```

这就是“粘包”：三条回复粘在一起。但解析方读完第一个 `+PONG\r\n` 就知道第一条结束了，接着读第二个，完全不需要猜。

反过来，半包也一样。先发半条命令：

```text
*2\r\n$3\r\nGET\r\n$3\r\nfo
```

等 0.3 秒没有任何回复——服务端知道 `$3` 声明了 3 个字节，还差一个 `o` 和结尾的 `\r\n`，所以不执行。补上 `o\r\n` 之后立刻收到 `$3\r\nbar\r\n`。

这也是“二进制安全”的来源：`SET bin "a\r\nb\x00c"` 写出去是 `$6\r\na\r\nb\x00c\r\n`，值里明明有 `\r\n` 和 `\0`，但长度写的是 6，解析方只按 6 个字节读，不会被内容骗到。

hiredis 里干这件事的是 `redisReader`：一个按前缀切帧的状态机，读到的数据先放进输入缓冲区，凑够一帧才回调上层。

![长度前缀分帧：粘包、半包、二进制安全](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213234020.png)

### 1.4 RESP3：Redis 6.0 起的新类型

发 `HELLO 3` 切换协议版本，回复本身就是一个 `%7` 开头的 Map。切过去之后：

| 场景 | RESP2 | RESP3 |
|---|---|---|
| `GET nope` | `$-1\r\n` | `_\r\n`（Null） |
| `HGETALL h` | `*4\r\n$1\r\na\r\n$1\r\n1...`（扁平数组） | `%2\r\n$1\r\na\r\n$1\r\n1...`（Map） |
| `ZSCORE zs m` | `$3\r\n1.5\r\n` | `,1.5\r\n`（Double） |
| 订阅推送 | 普通数组 `*3` | Push `>3` |
| 布尔、集合 | 无 | `#t`/`#f`、`~` |
| 属性、大数、二进制错误 | 无 | `|`、`(`、`!` |

更关键的变化在订阅态。RESP2 下，一条连接一旦 `SUBSCRIBE`，就只能再执行 `(P)SUBSCRIBE / (P)UNSUBSCRIBE / PING / QUIT / RESET`，发别的命令会被拒绝（实测 Redis 6.2 报错原文）：

```text
-ERR Can't execute 'get': only (P)SUBSCRIBE / (P)UNSUBSCRIBE / PING / QUIT / RESET are allowed in this context
```

原因在于 RESP2 的回复没有“类型标记”来区分“命令回复”和“服务端推送”，混在一条连接上客户端会分不清。RESP3 有了 `>` 开头的 Push 类型，这条限制就取消了：`HELLO 3` 之后先 `SUBSCRIBE news.it`，再发 `GET foo` 能正常返回 `$3\r\nbar\r\n`。

所以笔记里“发布订阅必须单独建连接”这句话**在 RESP2 下成立，在 RESP3 下不再是硬性限制**；但工程上仍建议独立连接——订阅连接会被推送持续占用，混进连接池会污染普通请求，背压和超时也不好管。

另外纠正一个用词：笔记说“必须使用 Redis 协议**加密**数据”。RESP 是**编码/序列化**，不是加密——全程明文，没有任何密钥，抓包就能看到命令内容。要加密得走 TLS（Redis 6 起支持 TLS）或 SSH 隧道。

## 二、Pipeline：把 N 次 RTT 压成 1 次

### 2.1 先算 RTT 的账

同步客户端执行 1000 次 `INCR`：发一条、阻塞等回复、再发下一条。耗时近似 `N × (RTT + exec)`。本机回环 RTT 约 70µs，1000 次就是 70ms 上下，实测 73–84ms。

pipeline 把 1000 条命令先全部写进发送缓冲区，再一次性读回 1000 个回复：耗时近似 `1 × RTT + N × exec`，实测 2ms。

![同步、Pipeline、异步的 RTT 账](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213246753.png)

笔记里的 305ms vs 14ms 也是同一笔账，只是那台机器的 RTT 更大。**换成 pipeline，同步客户端一样能跑出 14ms 甚至更快**——后面 6.1 节会用实测数据再说一次。

### 2.2 客户端怎么写

hiredis 的同步 pipeline 就两个函数：`redisAppendCommand` 只往输出缓冲区追加，`redisGetReply` 按发送顺序取回复：

```c
for (int i = 0; i < N; i++)
    redisAppendCommand(c, "INCR %s", KEY);

for (int i = 0; i < N; i++) {
    void *reply = NULL;
    redisGetReply(c, &reply);          /* 先写后读都在里面 */
    redisReply *r = (redisReply *)reply;
    if (r->type == REDIS_REPLY_INTEGER) last = r->integer;
    freeReplyObject(r);
}
```

注意三点：

1. 命令之间**不能有依赖**——发的时候拿不到前一条的结果；
2. 回复按发送顺序返回，和命令一一对应；
3. **pipeline 不是事务**：中间某条命令报错，后面的照样执行，也不会回滚。

### 2.3 案例：滑动窗口限流

需求：限制一个用户 10 秒内最多点赞 5 次。设计沿用笔记里的：

- key：`hist:10001:like`（用户 ID + 行为类型）；
- 结构：zset，score 存毫秒时间戳，member 也要唯一；
- 流程：`ZADD` 记录 → `ZREMRANGEBYSCORE` 删窗口外 → `ZCARD` 计数 → `EXPIRE` 续期；
- TTL：窗口长度 + 1 秒，避免冷用户长期占内存。

先看**能用的版本**——一条 Lua 脚本，服务端原子完成“清窗口 → 计数 → 记录”：

```lua
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local key = KEYS[1]
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local member = now .. ':' .. ARGV[3]

redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local count = redis.call('ZCARD', key)
if count >= limit then return 0 end

redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window + 1000)
return 1
```

这里有三处和笔记不一样，都是踩出来的：

**第一，member 不能只用时间戳。** 笔记说“score 和 member 均存储时间戳”。同一毫秒内来了两个请求，member 相同，`ZADD` 是更新而不是新增，`ZCARD` 就会少算。实测 8 个线程同时发，时间戳撞车很常见。给 member 拼一个唯一后缀（进程号 + 线程号，或者请求 ID）才安全。

**第二，顺序要“先判断再写入”。** 笔记的顺序是 `ZADD` 在前、`ZCARD` 在后：超限的请求也已经写进 zset 了，如果不撤回，它就会一直占着窗口名额，后面的人全被误杀。Lua 版先 `ZCARD`，满了直接返回 0，根本不写。

**第三，pipeline 扛不住并发。** 笔记自己说了“pipeline 不具备事务性”，却又用它做限流。四条命令打包发出去，Redis 并不承诺把它们当整体执行。我写了四种实现，8 个线程同时打同一个用户（limit=5，window=10s），各跑 5 轮：

```text
[lua     ] threads=8 limit=5 window=10000ms -> 放行 5，拒绝 3，ZCARD=5
[pipeline] threads=8 limit=5 window=10000ms -> 放行 5，拒绝 3，ZCARD=5
[separate] threads=8 limit=5 window=10000ms -> 放行 0–1，拒绝 8–7，ZCARD=0–1
[checkadd] threads=8 limit=5 window=10000ms -> 放行 8，拒绝 0，ZCARD=8
```

- `lua`：5 轮全部正好放行 5 个；
- `pipeline`：四条命令一次 write 出去，回环上基本被一次 read 读全，所以**看起来**也是原子的——但这是实现细节，不是语义保证；
- `separate`：同样四条命令逐条发，每条之间都有一个 RTT 的窗口，别的连接就插进来了。结果 8 个并发请求只放行 0–1 个，**误杀**；原因是一堆 `ZADD` 先挤进去，每个人 `ZCARD` 都看到超过 5；
- `checkadd`：更常见的朴素写法“先 `ZCARD` 再 `ZADD`”，8 个线程同时看到 0，全部放行，**超发**。

所以：**pipeline 适合“批量、无依赖、结果不参与下一步判断”的命令；凡是“读-判断-写”要在并发下保持正确，就用 Lua。** 限流的完整实现见 `08_rate_limit.c`，四种模式都在里面。

## 三、Pub/Sub：服务端主动推送

### 3.1 命令与消息格式

| 命令 | 作用 |
|---|---|
| `SUBSCRIBE ch [ch...]` | 订阅频道 |
| `PSUBSCRIBE pat [pat...]` | 订阅模式（glob 风格：`*`、`?`、`[abc]`、`\` 转义） |
| `UNSUBSCRIBE` / `PUNSUBSCRIBE` | 退订 |
| `PUBLISH ch msg` | 发布，返回当前投递次数 |
| `PUBSUB CHANNELS/NUMSUB/NUMPAT` | 查看订阅状态 |

订阅之后，服务端推过来的消息是数组：

- `["message", channel, payload]`：频道订阅；
- `["pmessage", pattern, channel, payload]`：模式订阅；
- 订阅/退订确认：`["subscribe", channel, 当前订阅总数]`。

实测（`05_pubsub.c`，同时订阅 `messagebox` 和模式 `news.*`）：

```text
[sub] subscribe channel=messagebox count=1
[sub] psubscribe channel=news.* count=2
[sub] message  channel=messagebox   payload=hello Mark
[sub] pmessage pattern=news.*       channel=news.it      payload=serie A
[sub] pmessage pattern=news.*       channel=news.showbiz payload=gossip
```

笔记里的 `news.*`、`*.news` 乱码其实是 `news.*` 和 `*.news`：`news.*` 匹配 `news.it`、`news.showbiz`；`*.news` 匹配 `hello.news`。注意模式匹配是 glob 不是正则，`.` 没有特殊含义。

### 3.2 为什么订阅连接要独立

原因在 1.4 节已经实测过：RESP2 的订阅连接不能执行普通命令。除此之外还有工程原因：

- 订阅连接没有“请求-响应”节奏，服务端随时推送，客户端必须一直挂着读事件；
- 连接池里的连接预期是“一问一答、用完归还”，订阅连接还回去就乱套了；
- 阻塞命令（`BLPOP`、`BRPOP`）也类似：服务端不回，连接就被占着，不能放回池子。

所以连接管理的原则是：**普通命令一条连接或一个池；阻塞命令单独连接；Pub/Sub 单独连接**。RESP3 下虽然能混用，但上面三个工程问题还在，建议照旧。

### 3.3 投递语义：at-most-once

Pub/Sub 是“推完就忘”：没有队列、不落盘、不补发。实测 `05_pubsub_loss.sh`：

```text
== 1. 订阅者 A 上线 ==
[pub] PUBLISH messagebox "msg-1 在线时发布" -> 1 个在线订阅者
== 2. 订阅者 A 下线 ==
== 3. A 离线期间发布两条 ==
[pub] PUBLISH messagebox "msg-2 离线期间发布" -> 0 个在线订阅者
[pub] PUBLISH messagebox "msg-3 离线期间发布" -> 0 个在线订阅者
== 4. 订阅者 A 重新上线，再发一条 ==
[pub] PUBLISH messagebox "msg-4 重连后发布" -> 1 个在线订阅者

===== 订阅者 A 前后两次上线收到的全部内容 =====
[sub] subscribe channel=messagebox count=1
[sub] message  channel=messagebox   payload=msg-1 在线时发布
[sub] subscribe channel=messagebox count=1
[sub] message  channel=messagebox   payload=msg-4 重连后发布
```

msg-2、msg-3 永久消失。另外两个细节：

- `PUBLISH` 返回的是**投递次数**，不是唯一客户端数。实测一个客户端同时 `SUBSCRIBE c1` 和 `PSUBSCRIBE c*` 后，`PUBLISH c1 hi` 返回 `:2`，它收到了 `message` 和 `pmessage` 各一条；
- Redis 重启后消息不会恢复；AOF 里持久化的是写命令，不会在重启时“补发”一条推送。

这里要纠正笔记的一处错位：笔记给“发布订阅”列了一组 ACID（原子性 Lua 满足、隔离性单线程、一致性不满足、持久性仅 AOF always 满足）。**ACID 是事务的属性，不是发布订阅的**。Pub/Sub 没有“提交/回滚”的概念，一条 `PUBLISH` 就是一次即时广播；AOF 也不会让它获得持久性——消费者离线时消息照样丢，跟 `appendfsync` 配成什么无关。

对比一下几种“消息”方案：

| 方案 | 持久化 | 消费组 / ack | 回溯 | 扇出 | 适合 |
|---|---|---|---|---|---|
| Pub/Sub | 否 | 否 | 否 | 广播给所有订阅者 | 公告、配置推送、keyspace 通知 |
| List + BLPOP | 是（在 Redis 里） | 无 ack，取出即删 | 否 | 竞争消费 | 简单任务队列 |
| Stream | 是 | 消费组 + XACK + PEL | 可按 ID 重读 | 广播或竞争 | 轻量可靠消息 |
| Kafka | 是 | 消费组 + offset | 是 | 分区消费 | 高吞吐日志/事件流 |

### 3.4 场景与集群里的真实情况

Pub/Sub 的典型用法：跑马灯/全站公告、配置变更通知、以及 Redis 自带的 **keyspace notifications**——把 `notify-keyspace-events` 配成例如 `KEA`，key 过期/删除时会往 `__keyspace@0__:<key>` 和 `__keyevent@0__:<event>` 发消息（实测该配置默认是空串，即关闭）。注意这是“事后通知”，不保证送达，不能拿它做可靠的事件总线。

笔记说“Redis Cluster 节点间默认采用 pub/sub 模式进行状态同步和消息传递”，这不对。集群节点之间走的是**集群总线（cluster bus）的二进制协议**，消息类型有 `CLUSTERMSG_TYPE_PING`、`CLUSTERMSG_TYPE_PUBLISH` 等，端口是服务端口 + 10000。用户态的 `PUBLISH` 在集群里会被广播到所有节点（`clusterPropagatePublish`），所以客户端连任意节点都能收到订阅消息，但节点间跑的不是 Redis 协议的 pub/sub。Redis 7.0 还加了分片 pub/sub（`SSUBSCRIBE` / `SPUBLISH`），按 slot 只在本分片内广播。

![Pub/Sub 模型与投递语义](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213250400.png)

## 四、事务：MULTI / EXEC / WATCH

### 4.1 先把命令名纠正过来

笔记里反复出现“开启事务：begin 或 start transaction；提交：commit；回滚：rollback”。**这些是 MySQL 的命令，Redis 里没有**。Redis 事务是这一组：

| 命令 | 作用 |
|---|---|
| `MULTI` | 开启事务，之后的命令只入队（返回 `QUEUED`） |
| `EXEC` | 按顺序执行队列里的所有命令，返回结果数组 |
| `DISCARD` | 清空队列并退出事务（注意：不是“回滚已执行的命令”，因为还没执行） |
| `WATCH key [key...]` | 在 MULTI 之前调用，监控 key；EXEC 时若被改过就放弃事务 |
| `UNWATCH` | 取消监控（EXEC/DISCARD 后会自动取消） |

实测一次成功的事务（`06_transaction.c`）：

```text
A: WATCH score               -> STATUS OK
A: GET score                 -> STRING "10"
A: MULTI                     -> STATUS OK
A: SET score 20              -> STATUS QUEUED
A: EXEC                      -> ARRAY(1): OK
A: GET score                 -> STRING "20"
```

### 4.2 两种错误，两种命运

这是 Redis 事务最反直觉的地方，必须分清：

**入队错误**（语法错误、未知命令、参数个数不对）：命令入队时就报错并给客户端打上标记，`EXEC` 返回 `EXECABORT`，**整队一条都不执行**：

```text
A: MULTI                     -> STATUS OK
A: SET q:k (缺参数)          -> ERROR  ERR wrong number of arguments for 'set' command
A: SET q:k2 v                -> STATUS QUEUED
A: EXEC                      -> ERROR  EXECABORT Transaction discarded because of previous errors.
A: GET q:k2                  -> NIL
```

**运行时错误**（类型不对、值不是整数等）：入队时看不出来，`EXEC` 时该条返回错误，**其余命令照常执行，已执行的不会撤销**：

```text
A: MULTI                     -> STATUS OK
A: LPUSH t:k a               -> STATUS QUEUED
A: INCR t:k (WRONGTYPE)      -> STATUS QUEUED
A: SET t:k2 v2               -> STATUS QUEUED
A: EXEC                      -> ARRAY(3): 1 [ERROR: WRONGTYPE Operation against a key holding the wrong kind of value] OK
A: GET t:k2                  -> STRING "v2"
```

所以 Redis 事务不是教科书里“要么全做要么全不做”的原子性，官方文档也直接说它不提供回滚。笔记写“原子性通过队列机制保证”，只说对了一半：队列保证的是**连续执行、不被其他客户端穿插**，不是出错回滚。

### 4.3 WATCH 才是乐观锁

`MULTI/EXEC` 本身只是“攒一批、连续执行”，它**没有冲突检测**。乐观锁来自 `WATCH`：在 `MULTI` 之前监控 key，`EXEC` 时比较这些 key 从 `WATCH` 之后有没有被改过（任何客户端，包括自己），改过就返回 nil 并丢弃队列。

实测并发冲突：

```text
A: WATCH score               -> STATUS OK
A: GET score                 -> STRING "10"
B: SET score 50              -> STATUS OK
A: MULTI                     -> STATUS OK
A: SET score 20              -> STATUS QUEUED
A: EXEC                      -> NIL
A: GET score                 -> STRING "50"
```

几个容易忽略的细节（都实测过）：

- `WATCH` 必须在 `MULTI` 之前；在 `MULTI` 里 `WATCH` 会报 `-ERR WATCH inside MULTI is not allowed`；
- 自己改也会导致失败：`WATCH k` → `SET k 2` → `MULTI` → `SET k 3` → `EXEC` 返回 nil，值保持 2；
- `EXEC` 或 `DISCARD` 之后自动 `UNWATCH`；`EXEC` 返回 nil 后重试要重新 `WATCH`；
- 被 WATCH 的 key 过期/被删也算“被修改”；
- `DISCARD` 只是清空队列，不是回滚；
- `EXEC` 返回 nil 后，业务层要自己决定重试还是放弃。

纠错：笔记说“事务采用乐观锁实现，若事务执行中 key 被修改则取消事务”。准确说法是：**只有 WATCH 过的 key 才会被检测，检测窗口是 WATCH 到 EXEC 之间**；没有 WATCH 的事务不会因为“别人改了 key”而取消。

### 4.4 ACID 逐条对照

| 特性 | Redis 的实际情况 | 笔记的说法 | 结论 |
|---|---|---|---|
| 原子性 | 单命令原子；MULTI/EXEC 保证队列连续执行，但运行时错误不回滚 | “通过队列机制保证” | 不完整，只是执行原子，不是回滚原子 |
| 一致性 | 只保证类型/语法层面的约束（WRONGTYPE 会报错），不保证业务一致性（扣款成功、加款失败是可能的） | “通过 WATCH 和单线程保证” | 不准确；WATCH 保证的是冲突检测，不是一致性 |
| 隔离性 | 单线程顺序执行，EXEC 期间不穿插其他客户端命令 | “单线程天然保证” | 成立 |
| 持久性 | 取决于 AOF 与 `appendfsync`：`always` 每条刷盘，`everysec` 最多丢 1 秒，`no` 交给 OS | “仅 AOF always 满足” | 基本成立，但要说清 everysec 的 1 秒窗口 |

同样，“Lua 满足原子性和隔离性、不满足一致性和持久性”这种说法也把“原子性”混成了“可回滚”。Lua 的原子性指的是**执行期间不被打断**，不是“出错能撤回”——下一章用实测说明。

![事务与 WATCH 流程](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213257495.png)

## 五、Lua：把“判断 + 写入”放进一次原子执行

### 5.1 EVAL、EVALSHA 与 SCRIPT 家族

```bash
EVAL script numkeys key [key ...] arg [arg ...]     # 直接带脚本
EVALSHA sha1 numkeys key [key ...] arg [arg ...]    # 只带 SHA1
SCRIPT LOAD script                                   # 预加载，返回 sha1
SCRIPT EXISTS sha1 [sha1 ...]
SCRIPT FLUSH [ASYNC|SYNC]
SCRIPT KILL
```

实测（`07_lua.c`，分数翻倍脚本，key 不存在时按 1 处理）：

```text
EVAL #1                            -> INTEGER 2
EVAL #2                            -> INTEGER 4
SCRIPT LOAD                        -> STRING "5d826d20cc82928f4baf70dbbbd6ebbed87796d4"
EVALSHA                            -> INTEGER 8
SCRIPT EXISTS                      -> ARRAY(1): 1
SCRIPT FLUSH                       -> STATUS OK
EVALSHA                            -> ERROR  NOSCRIPT No matching script. Please use EVAL.
EVAL fallback                      -> INTEGER 16
EVALSHA again                      -> INTEGER 32
```

注意最后两步：`EVAL` 回退执行之后，`EVALSHA` 又能用了——说明 **EVAL 也会把脚本按 SHA1 缓存**。笔记说“EVAL 每次执行都需要编译脚本，速度较慢”，不准确：第一次 EVAL 编译并缓存，之后同脚本的 EVAL 直接命中缓存；EVALSHA 省掉的主要是每次把脚本正文发过去的带宽和解析。另外，Redis 7.0 起还有 `FUNCTION`（函数库），脚本可以命名、随 AOF/RDB 持久化，那是另一套机制。

生产上的标准用法：

1. 启动时 `SCRIPT LOAD` 所有脚本，把返回的 sha1 存到配置/常量里；
2. 调用走 `EVALSHA`；
3. 收到 `NOSCRIPT` 时用 `EVAL` 重试一次（自动重新缓存），或者重新 `SCRIPT LOAD`；
4. 热更新不要直接 `SCRIPT FLUSH`：它清空的是整个实例的脚本缓存，集群里还要逐节点清，清完到重新加载之间所有客户端都会 `NOSCRIPT`。更平滑的做法是改脚本内容得到新 SHA1，新旧并存，或者用 `EVAL` 回退兜底。

### 5.2 原子性 ≠ 可回滚

脚本执行期间 Redis 不处理别的命令，这是“原子”；但脚本中途报错，前面已经执行的写命令不会撤销：

```text
EVAL (SET 后 LPUSH 报错) -> ERROR  ERR Error running script ... WRONGTYPE Operation against a key holding the wrong kind of value
GET lua:bad              -> STRING "x"
```

`SET lua:bad x` 已经生效了。想让脚本自己兜住错误，用 `redis.pcall`（返回一个带 `err` 字段的表，脚本可以继续走）：

```text
EVAL (pcall) -> STRING "caught: WRONGTYPE Operation against a key holding the wrong kind of value"
```

还有几个返回值转换的坑（实测）：

| Lua 返回 | RESP 结果 |
|---|---|
| `3.7` | `:3`（**小数被截断**，不是四舍五入） |
| `true` | `:1` |
| `false` | nil |
| `{1, 'two', 3}` | 数组 `*3` |

以及两条硬规矩：

- **key 必须通过 `KEYS` 传**，不要写死在脚本里。集群模式下 Redis 要靠 `numkeys` 和 `KEYS` 做 slot 路由；运维审计也靠它；
- 不要在脚本里用客户端的“当前时间/随机数”做写入决策。用 `redis.call('TIME')` 取服务端时间；从 Redis 5.0 起默认按“效果复制”（把写命令传播给从库/AOF）而不是复制整个脚本，但这不代表可以随便引入不确定性。

### 5.3 长脚本会阻塞整个实例

Redis 执行脚本是单线程的，一个死循环脚本会把所有客户端卡住。`lua-time-limit` 默认 5 秒，超时后 Redis 开始回复 `BUSY`，但不会自动杀掉脚本。实测：

```text
B PING while busy: -BUSY Redis is busy running a script. You can only call SCRIPT KILL or SHUTDOWN NOSAVE.
B SCRIPT KILL (只读脚本): +OK
A gets: -ERR Error running script ... Script killed by user with SCRIPT KILL...
B SCRIPT KILL (已经写过数据的脚本): -UNKILLABLE Sorry the script already executed write commands against the dataset. You can either wait the script termination or kill the server in a hard way using the SHUTDOWN NOSAVE command.
```

所以笔记里“脚本阻塞时使用 SCRIPT KILL 终止执行”要补全：**`SCRIPT KILL` 只能杀还没有执行过写命令的脚本**；一旦脚本写过数据，只能等它自己结束，或者 `SHUTDOWN NOSAVE`（会丢未落盘数据）。写脚本时一定要保证有界循环，别在大集合上做全量遍历。

### 5.4 和 MySQL 存储过程比，差别在哪

笔记说“MySQL 存储过程不具备事务性和原子性”，这是错的。MySQL 存储过程本身运行在存储引擎的事务上下文里：InnoDB 支持事务、回滚和崩溃恢复；默认 `autocommit=1` 时每条 SQL 各自提交，想让整个存储过程原子，需要显式 `START TRANSACTION` / `COMMIT` / `ROLLBACK` 或者关掉 autocommit。它不是“没有事务性”，而是“不会自动把多条语句包成一个事务”。

真正的差别在语义上：

| 维度 | Redis Lua | MySQL 存储过程（InnoDB） |
|---|---|---|
| 执行期间是否被穿插 | 否，单线程一次跑完 | 是，靠锁 / MVCC 做并发控制 |
| 出错能否回滚 | 不能，已执行的写保留 | 能，事务回滚 |
| 网络往返 | 1 次 `EVAL`/`EVALSHA` | 1 次 `CALL`，但内部 SQL 仍在服务端 |
| 失败重试 | 由客户端决定 | 死锁/锁等待超时可重试 |
| 适合 | 短小、确定、无阻塞的“读-判断-写” | 复杂业务逻辑、多表事务 |

![MULTI+WATCH 与 Lua 对比](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213240073.png)

## 六、异步连接：Reactor + hiredis

### 6.1 同步慢在哪，异步快在哪

同步客户端的线程模型是“一个线程一条连接，发完就阻塞在 `recv` 上等 RTT”。要同时维护 100 条连接，就得开 100 个线程（或者线程池 + 连接池），每个线程大部分时间都在等网络。

异步客户端是“非阻塞 socket + 事件循环”：调用 `redisAsyncCommand` 只是把命令编码后塞进输出缓冲区，立刻返回；socket 可写时事件循环把数据写出去，可读时读回来、按 RESP 拆帧、触发回调。一个线程可以管成百上千条连接。

但要再强调一次 2.1 的结论：**上面 1000 次 INCR 的 20 倍提升，来自“1 次 RTT vs 1000 次 RTT”，pipeline 和异步都做得到**。异步真正多出来的是：单线程管理多连接、不阻塞主线程、把等待时间让给别的任务。笔记把 20 倍归给“异步连接”，是把两件事混成了一件。

### 6.2 非阻塞 connect 的真实流程

```c
int fd = socket(AF_INET, SOCK_STREAM, 0);
fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
/* 常见 rc == -1 && errno == EINPROGRESS：三次握手还在路上 */
/* 回环上也可能直接返回 0：连接已经建好 */
```

把 fd 注册 `EPOLLOUT`（连接建立过程中 socket 可写意味着握手有结果了）。等 `EPOLLOUT` 到来后，**必须用 `getsockopt(fd, SOL_SOCKET, SO_ERROR, ...)` 检查连接是否真的成功**——可写也可能是连接失败（比如 `ECONNREFUSED`）。hiredis 在 `redisAsyncHandleWrite` 里调用 `__redisAsyncHandleConnect` → `redisCheckConnectDone`，做的就是这件事；我们自己的适配器只需要在可写事件里调 `redisAsyncHandleWrite`。

笔记写“非阻塞 connect 会立即返回 -1，errno 为 EINPROGRESS”。`EINPROGRESS` 是常见情况但不是唯一情况（回环可能立即成功），而且笔记漏了 `SO_ERROR` 这一步——不检查就会把失败的连接当成功。

### 6.3 发送与接收：半写、半包

发送不是一次 `write` 就完事：

- `write` 返回值 `n < len`：只写进去一部分，剩下的留在用户态输出缓冲区，继续关注 `EPOLLOUT`；
- `write` 返回 `-1` 且 `errno == EAGAIN/EWOULDBLOCK`：内核发送缓冲区满了，同样等下一次可写；
- 全部写完后注销写事件，只保留读事件。

hiredis 的 `redisBufferWrite` 处理的就是这些，适配器只需要在 `addWrite` / `delWrite` 钩子里加减 `EPOLLOUT`。

接收侧：可读时 `read` 到输入缓冲区，`redisReader` 按 RESP 长度前缀切出完整回复，`redisProcessCallbacks` 依次调用回调。半包留在缓冲区等下次可读，粘包一次切出多条——这就是 1.3 节那套规则在代码里的落地。

### 6.4 hiredis 的 6 个钩子与“首成员继承”

hiredis 的异步 API 不内置事件循环，它只暴露 `redisAsyncContext.ev` 里的 6 个函数指针：

| 钩子 | 什么时候被 hiredis 调用 | 适配器要做什么 |
|---|---|---|
| `addRead` / `delRead` | 需要 / 不再需要读事件 | 往 reactor 加 / 删 `EVENT_READ` |
| `addWrite` / `delWrite` | 有数据要写 / 写完了 | 加 / 删 `EVENT_WRITE` |
| `cleanup` | 上下文释放前 | 摘掉所有事件、取消定时器、释放适配器数据 |
| `scheduleTimer` | 设置了命令/连接超时 | 注册定时器，到点调 `redisAsyncHandleTimeout` |

适配器里最巧的一处是对象“继承”。Reactor 只认识 `event_t`，hiredis 只认识 `redisAsyncContext`，两边怎么连起来？把 `event_t` 放在自定义结构体的**第一个成员**：

```c
typedef struct redisEvent_t {
    event_t ev;                 /* ← 必须是第一个成员，偏移量 0 */
    redisAsyncContext *ac;      /* 反向指针 */
    reactor_t *r;
    long long timer_id;
    int in_callback, deleted;
} redisEvent_t;

static void on_event(event_t *ev, int revents) {
    redisEvent_t *rev = (redisEvent_t *)ev;   /* 首地址相同，直接强转 */
    rev->in_callback = 1;
    if (!rev->deleted && (revents & (EVENT_READ | EVENT_ERR)))
        redisAsyncHandleRead(rev->ac);
    if (!rev->deleted && (revents & (EVENT_WRITE | EVENT_ERR)))
        redisAsyncHandleWrite(rev->ac);
    rev->in_callback = 0;
    if (rev->deleted) free(rev);
}
```

`event_t*` 和 `redisEvent_t*` 的值相同，C 标准保证结构体首成员的地址等于结构体地址，所以强转合法。这就是笔记里说的“通过 C 语言继承方式实现对象兼容”，落到代码就是这三行。

![Reactor + hiredis 适配器](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222213228685.png)

### 6.5 一次异步请求的完整路径

以 `04_async_incr.c` 为例：

1. `redisAsyncConnect` 创建非阻塞 socket 并发起 connect；
2. `redisAttachEpoll(ac, loop)` 挂上 6 个钩子；
3. `redisAsyncSetConnectCallback(ac, on_connect)`——**这一步内部会调 `addWrite`**；
4. 事件循环等到 `EPOLLOUT`，调 `redisAsyncHandleWrite` → 连接成功 → `on_connect`；
5. `on_connect` 里 `AUTH`、`DEL`，再循环 1000 次 `redisAsyncCommand(ac, on_reply, ...)`，命令全进输出缓冲区；
6. 事件循环继续把缓冲区写完，等 `EPOLLIN`；
7. 每读回一批回复，`redisReader` 切帧，`on_reply` 被调用一次，计数到 1000 时 `redisAsyncDisconnect` + `reactor_stop`。

`05_pubsub.c` 用的是同一套 reactor：区别只是 `on_connect` 里发的是 `SUBSCRIBE` / `PSUBSCRIBE`，之后连接上不再有“请求”，只等推送触发 `on_pubsub`。

### 6.6 踩坑：attach 必须在 setConnectCallback 之前

这是写代码时真实挂死的一次。第一版顺序是：

```c
redisAsyncSetConnectCallback(ac, on_connect);   /* 先设回调 */
redisAttachEpoll(ac, loop);                      /* 后挂适配器 */
```

程序跑起来后事件循环一直等，连接回调永远不触发。原因在 hiredis 源码里：`redisAsyncSetConnectCallback` 末尾会调用 `_EL_ADD_WRITE(ac)`，而宏里写着 `if (ctx->ev.addWrite) ...`——设回调时钩子还是 `NULL`，这次注册被静默跳过；后面 attach 只填了函数指针，不会补注册。改成先 attach 再设回调，立刻正常。

同样的顺序问题还有 `AUTH`：如果连接还没建立就把 `SUBSCRIBE` 排进队列，再在 `on_connect` 里发 `AUTH`，那么先发出去的是 `SUBSCRIBE`，会被 `NOAUTH` 拒绝。正确做法是所有命令（包括 `AUTH`）都在 `on_connect` 里按顺序排队，`AUTH` 排第一。

### 6.7 线程模型与边界

- **`redisAsyncContext` 不是线程安全的**：一个上下文只能在一个事件循环线程里用。多线程要么每线程独立 context + 独立事件循环，要么加锁并把回调投递回事件循环线程。
- **阻塞命令会占住连接**：在异步连接上发 `BLPOP key 0`，服务端不回复，后面的命令都排在它后面。阻塞命令要用单独连接（同步线程或单独的异步上下文）。
- **输出缓冲区会涨**：异步调用不等待回复，循环里狂发命令会把 hiredis 的输出缓冲和 Redis 的输出缓冲撑大。Redis 对 pubsub 客户端有 `client-output-buffer-limit pubsub 32mb 8mb 60` 之类的默认限制，超了会被断开。要有背压：限制在途请求数，收到回调再发下一批。
- **超时要自己管**：hiredis 1.5 提供 `redisAsyncSetTimeout(ac, tv)` 设置命令超时，连接超时通过 `redisConnectWithOptions` 的 `connect_timeout` 配置；到点由 `scheduleTimer` 钩子触发 `redisAsyncHandleTimeout`。不设超时的话，服务端卡住或网络半开，回调可能永远不来。
- **回调里的生命周期**：在回调里调用 `redisAsyncDisconnect` / `redisAsyncFree` 是允许的，hiredis 会延后真正释放；适配器的 `cleanup` 可能发生在回调执行过程中，所以 `redisEvent_t` 里要有 `in_callback` / `deleted` 标志，把 `free` 推迟到 `on_event` 返回之后。上面 `on_event` 的写法就是这个套路。
- **断线重连**：hiredis 不会自动重连，`on_disconnect` 里要自己决定重建上下文、重新 `AUTH`、重新订阅，并处理断线期间未完成的请求（重发还是失败回调）。

## 七、动手：代码目录与运行结果

代码放在服务器 `/root/study/middleware/redis`（本机副本在 `redis-proto/code`），环境是 Ubuntu 24.04、gcc 13.3、hiredis 1.5.0（`/usr/local`）、Redis 6.2.23（Docker 容器 `redis6`，映射 6379，开了 `requirepass`，`appendonly yes`、默认 `appendfsync everysec`）。

```text
/root/study/middleware/redis
├── Makefile
├── README.md
├── common.h
├── reactor.h / reactor.c            # epoll Reactor + 定时器 + event_t
├── redis_epoll.h / redis_epoll.c    # hiredis 6 钩子适配器
├── 01_resp_raw.py                   # 原始 socket 看 RESP / RESP3 / 订阅态
├── 02_sync_incr.c                   # 同步 1000 次 INCR
├── 03_pipeline_incr.c               # 同步 + pipeline
├── 04_async_incr.c                  # Reactor + hiredis 异步
├── 05_pubsub.c                      # 异步订阅 / 同步发布
├── 05_pubsub_loss.sh                # 离线丢消息演示
├── 06_transaction.c                 # WATCH / MULTI / EXEC / DISCARD
├── 07_lua.c                         # EVAL / EVALSHA / NOSCRIPT / pcall
└── 08_rate_limit.c                  # 限流四种实现对比
```

编译与运行：

```bash
cd /root/study/middleware/redis
make
export REDIS_PASS=你的密码

python3 01_resp_raw.py
./bin/02_sync_incr
./bin/03_pipeline_incr
./bin/04_async_incr
./bin/06_transaction
./bin/07_lua
for m in lua pipeline separate checkadd; do ./bin/08_rate_limit $m 8 5 10000; done
./bin/05_pubsub sub messagebox "news.*" &
./bin/05_pubsub pub messagebox "hello Mark"
bash 05_pubsub_loss.sh
```

关键实测结果汇总：

| 场景 | 结果 |
|---|---|
| 1000 次 INCR，同步逐条 | 73–84 ms |
| 1000 次 INCR，pipeline | 2 ms |
| 1000 次 INCR，异步 Reactor | 2–3 ms |
| 限流 8 并发 / 限 5，Lua | 放行 5，拒绝 3，ZCARD=5 |
| 限流 8 并发 / 限 5，pipeline | 放行 5，拒绝 3（回环上像原子，不是保证） |
| 限流 8 并发 / 限 5，四条命令逐条发 | 放行 0–1，拒绝 8–7（误杀） |
| 限流 8 并发 / 限 5，先查后写 | 放行 8，拒绝 0（超发） |
| WATCH 后被别人改 | EXEC 返回 nil，值保持别人的写入 |
| EXEC 内 WRONGTYPE | 该条报错，其余命令继续，不回滚 |
| 入队语法错误 | EXEC 返回 EXECABORT，整队不执行 |
| SCRIPT FLUSH 后 EVALSHA | NOSCRIPT；EVAL 回退后 EVALSHA 恢复 |
| 只读死循环脚本 | SCRIPT KILL 返回 OK，其他客户端先收到 BUSY |
| 写过数据的死循环脚本 | SCRIPT KILL 返回 UNKILLABLE |

## 八、踩坑清单

1. **attach 顺序**：`redisAttachEpoll` 要在 `redisAsyncSetConnectCallback` 之前，否则 `addWrite` 被跳过，事件循环永远等不到连接。
2. **hiredis 格式串不支持引号分组**：`redisCommand(c, "EVAL \"...\" 1 k")` 会被按空格拆成多个参数，`numkeys` 变成一个非整数，报 `ERR value is not an integer or out of range`。带空格的脚本一律用 `%s` 传。
3. **AUTH 必须是第一条命令**：连接建立前先把 `SUBSCRIBE` 排队、再在 `on_connect` 里发 `AUTH`，顺序就反了，订阅会收到 `NOAUTH`。
4. **nil 与空串**：`$-1` 是 nil，`$0\r\n\r\n` 是空串；RESP3 的 nil 是 `_`。数组元素也可能是 nil。
5. **订阅态限制只在 RESP2**：RESP3 用 `>` Push 类型后可以同连接跑普通命令；但工程上仍建议独立连接。
6. **PUBLISH 返回投递次数**：同一客户端同时命中频道和模式会收到两条，返回 2；离线消费者不计入。
7. **限流 member 要唯一**：同一毫秒的 `ZADD` 会覆盖，`ZCARD` 少算；用“时间戳 + 唯一后缀”。
8. **pipeline 不是事务也不是原子**：限流这种“读-判断-写”用 Lua；pipeline 只适合批量无依赖命令。
9. **EVAL 也会缓存脚本**：EVALSHA 省的是正文传输；`SCRIPT FLUSH` 有全局窗口，别在热更新时直接用。
10. **SCRIPT KILL 不是万能的**：写过数据的脚本杀不掉，只能等或 `SHUTDOWN NOSAVE`；脚本必须有界。
11. **异步不等于快 20 倍**：20 倍来自 1 次 RTT vs 1000 次；pipeline 同样能跑到 2ms。异步的收益是单线程多连接和不阻塞。
12. **非阻塞 connect 后要查 `SO_ERROR`**：可写不代表连接成功；`EINPROGRESS` 也不是唯一返回值。
13. **异步回调的生命周期**：`redisAsyncDisconnect` 可以在回调里调，但适配器释放要延后到事件回调返回之后，用 `in_callback` / `deleted` 两个标志兜住。

## 九、小结

把整篇压成一条线：

- **RESP** 用“类型字节 + 长度前缀”把命令和回复切成帧，二进制安全，粘包半包都能自己切；RESP3 增加了 Map、Double、Push 等类型，还解除了订阅态不能跑普通命令的限制。
- **Pipeline** 把 N 次 RTT 压成 1 次，但它不是事务、不保证原子；限流这类“判断 + 写入”交给 Lua。
- **Pub/Sub** 是 at-most-once 的即时广播：不存、不补、重启即清；要可靠用 Stream 或 Kafka。集群节点间走的是二进制集群总线，不是 Redis 协议 pub/sub。
- **事务** 的命令是 MULTI/EXEC/DISCARD/WATCH；入队错误整队不执行，运行时错误只错那一条、不回滚；乐观锁来自 WATCH，不是 MULTI 本身。
- **Lua** 原子执行但不可回滚，EVAL 也缓存，EVALSHA 失败要能回退；长脚本会卡住整个实例，SCRIPT KILL 只杀没写过数据的脚本。
- **异步** 的底座是非阻塞 socket + 事件循环 + hiredis 的 6 个钩子；适配器的关键是“首成员继承 event_t”，以及 attach 的顺序、超时、背压、生命周期这几件工程事。

记住几个数字和命令：`77ms → 2ms`（1000 次 INCR 的 RTT 账）、`8 并发 / 限 5：Lua 放行 5、逐条发放行 0–1、先查后写放行 8`、`*3\r\n$3\r\nSET\r\n`、`+OK` / `$-1` / `_`、`MULTI` / `EXEC` / `WATCH`、`EVAL` / `EVALSHA` / `NOSCRIPT`、`addRead` / `addWrite` / `cleanup` / `scheduleTimer`。下次再写一个 Redis 客户端，你会清楚每一步在跟谁打交道。
