+++
date = '2026-12-22T19:48:48+08:00'
draft = false
title = 'Redis 相关命令详解及其原理'
summary = '从一条 SET teacher mark 出发，把五大数据类型、底层编码（SDS / listpack / quicklist / dict / 跳表）、原子命令（INCR / SETNX / 位运算）和典型应用（分布式锁、排行榜、限流、签到）串成一条线'
weight = 1
+++

## 引子：一条 `SET teacher mark` 经过了什么

打开 redis-cli，敲下两行命令：

```bash
127.0.0.1:6379> SET teacher mark
OK
127.0.0.1:6379> GET teacher
"mark"
```

看起来平平无奇。但只要多问几个"为什么"，Redis 的几乎全部设计都会浮出来：

- 为什么它敢把所有数据放内存？断电了怎么办？
- 为什么 `SET teacher mark` 之后 `OBJECT ENCODING teacher` 是 `embstr`，而 `SET n 1000` 是 `int`？
- 为什么 `INCR counter` 返回的是新值，而不是像 `SET` 那样回一个 `OK`？
- 为什么 `SETNX` 一条命令就能当分布式锁？它真的够吗？
- 为什么 `ZADD` 能同时撑起排行榜、延迟队列和滑动窗口限流？

这篇的主线只有一句：**Redis 的快，来自"数据常驻内存 + 单线程原子执行 + 按数据规模自动切换编码"这三个决定；五大数据类型的命令与场景，都是这三条的直接推论。**

先看一张总览图。一条命令从客户端发出到拿到响应，大致经过五步：

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222195708770.png" alt="" width="940" data-align="center" />

下面按"是什么 → 有哪些类型 → 底层怎么存 → 命令为什么这么设计 → 怎么用 → 怎么验证 → 哪里会踩坑"的顺序展开。

---

## 一、Redis 是什么：名字里的三个关键词

### 1.1 Remote Dictionary Service：远程、字典、服务

**Remote（远程）**：Redis 是独立运行的一个进程，不是嵌在业务进程里的库。多个服务通过 TCP 连到同一个 Redis 节点，共享同一份数据。交互是典型的**请求-响应模型**：客户端发一条命令，服务端执行后返回结果，一条连接可以反复用。协议叫 RESP（Redis Serialization Protocol），成功是 `+OK`，整数是 `:1`，字符串是 `$4\r\nmark\r\n`，数组是 `*2\r\n...`。

**Dictionary（字典）**：所有数据都是 `key → value`，通过 key 直接索引，没有关系型数据库那套 B+ 树、SQL 解析、执行计划。key 是用户自定义的字节串；所有操作都必须先明确指定 key。

**Service（服务）**：它对外提供的是"共享数据存储"这个服务，而不是某种具体业务。你可以把它当成一个放在网络另一头的、巨大的哈希表。

| 关键词 | 含义 | 落到使用上 |
|---|---|---|
| Remote | 独立进程、TCP 连接、请求-响应 | 多台服务器共享数据；一次命令至少一次网络往返 |
| Dictionary | key 直接索引 value，无 SQL、无 B+ 树 | 操作必须带 key；没有"全表扫描"式的查询模型 |
| Service | 独立部署、集中存储 | 数据在内存里，持久化和容量要自己规划 |

### 1.2 为什么快：内存、单线程、编码

**第一，数据常驻内存，读写路径上没有磁盘 IO。** 内存访问大约在百纳秒（10⁻⁷ s）量级，HDD 寻道在毫秒（10⁻²～10⁻³ s）量级，SSD 随机读在几十到几百微秒（10⁻⁴ s）量级——"快 10⁶ 倍"只对 HDD 寻道成立，换成 SSD 差距会小得多。而且线上一次 Redis 调用的延迟，大头通常是**网络 RTT**（同机房约 0.1～0.5 ms），而不是内存访问。这也是为什么 pipeline 和 Lua 批量执行能显著提升吞吐：省的是 RTT，不是内存访问。

**第二，命令执行是单线程的。** 所有命令在一个事件循环里排队、逐条执行，没有锁竞争、没有上下文切换，单条命令天然原子。这是 `INCR`、`SETNX` 能放心用的根本原因。但要注意两点：

- "单线程"指的是**命令执行**。Redis 4.0 起有后台线程做异步释放（`UNLINK`），6.0 起网络读写可以配 I/O 线程（`io-threads`，默认关闭），但命令执行仍然是一个线程。
- 单线程的另一面是**慢命令会阻塞所有人**。`KEYS *`、对大 hash 做 `HGETALL`、对大 list 做 `LRANGE 0 -1`，都会让整个实例卡住。

**第三，编码随数据规模自动切换。** 数据少的时候用紧凑结构（embstr、listpack、intset）省内存；数据多了换成哈希表、跳表、quicklist 换速度。同一套命令，背后可能是完全不同的数据结构——这正是 `OBJECT ENCODING` 想告诉你的东西。

最后补一句持久化：纯内存意味着进程重启或机器断电，没落盘的数据就没了。Redis 用 RDB（快照）和 AOF（追加日志）做持久化，但那是另一条链路，不在读写热路径上；不配置持久化，Redis 就只是一个"很快但会丢"的缓存。

> 所以，Redis 的"快"不是单一的"内存快"，而是**内存 + 单线程免锁 + 紧凑编码 + 协议简单**一起省出来的；理解这一点，才能理解后面那些看起来奇怪的命令设计。

### 1.3 key-value 模型的边界：类型由第一条写命令定型

Redis 的所有 key 都是字节串（SDS），value 才有类型。**value 的类型由第一条写命令决定**，之后只能执行该类型的命令，直到 `DEL` 掉重建。比如：

```bash
127.0.0.1:6379> SET strkey v
OK
127.0.0.1:6379> LPUSH strkey x
(error) WRONGTYPE Operation against a key holding the wrong kind of value
```

`SET` 只能操作 string，`LPUSH` 只能操作 list，`SADD` 只能操作 set。写错命令不会"自动转换类型"，只会报 `WRONGTYPE`。

需要区分**类型（type）**和**编码（encoding）**：

- `TYPE key` 返回逻辑类型：`string` / `list` / `hash` / `set` / `zset` / `stream`；
- `OBJECT ENCODING key` 返回底层编码：`int` / `embstr` / `raw` / `listpack` / `quicklist` / `hashtable` / `intset` / `skiplist` 等。

编码会随着数据量自动升级，但逻辑类型不变。另外，"value 为空时 key 自动删除"只对集合类型成立：list/hash/set/zset 删掉最后一个元素后，key 会消失；string 的空串 `""` 是一个合法值，key 仍然存在。

> 所以，把 Redis 理解成"**一个巨大的哈希表，key 是字节串，value 带类型标签和编码标签**"，比理解成"缓存"更接近本质。

---

## 二、五种数据类型：不是五个"字符串"，是五种访问模式

Redis 没有显式的"建表"或"创建集合"语句——类型是写出来的。核心是五种：string、list、hash、set、zset；此外还有 stream（消息队列）、HyperLogLog（基数统计）、bitmap（位图，本质是 string）、GEO（地理位置）等。

### 2.1 string：二进制安全的字节串

string 不是 C 语言里以 `\0` 结尾的字符串，而是**带长度信息的字节串**：长度存在 SDS 头里，所以内容可以包含任意字节（包括 `\0`），可以存图片、Protobuf、序列化对象。它仍然会在末尾补一个 `\0`，只是为了兼容 C 字符串函数，并不影响二进制安全。最大长度 512MB。

常用命令：

```bash
SET key value [EX seconds|PX ms|NX|XX]
GET key
INCR key / DECR key / INCRBY key n / DECRBY key n
SETNX key value
APPEND key value / STRLEN key
SETBIT key offset 0|1 / GETBIT key offset / BITCOUNT key [start end]
```

典型场景：计数器（`INCR`）、分布式 ID、session、对象 JSON、分布式锁标记、bitmap 签到。

### 2.2 list：双端队列

list 是按插入顺序排列的序列。底层是 **quicklist**：外层一个双向链表（不是循环链表），每个节点是一段连续内存（Redis 7.0 起是 listpack，7.0 之前是 ziplist），节点里塞多个元素。头尾插入/弹出都是 O(1)，按索引访问是 O(n)。

它的能力不是"链表"本身，而是**双端操作**：

- 栈：同侧进同侧出，`LPUSH` + `LPOP`；
- 队列：一侧进另一侧出，`LPUSH` + `RPOP`；
- 双端队列：两端都能进出，`LPUSH`/`RPUSH` + `LPOP`/`RPOP`；
- 阻塞队列：`BLPOP`/`BRPOP`，没数据就等，直到超时。

注意 list **不能当堆用**——堆是按优先级取最值，list 只能按位置取；需要优先级就用 zset，或者在应用层自己维护堆。

常用命令：`LPUSH`/`RPUSH`、`LPOP`/`RPOP`、`LRANGE`、`LLEN`、`LINDEX`、`LTRIM`、`BLPOP`/`BRPOP`、`LMOVE`。

典型场景：朋友圈时间线、评论列表、最近 N 条记录（`LPUSH` + `LTRIM`）、简单任务队列。

### 2.3 hash：field 唯一的字典

一个 key 对应多个 `field → value`，field 唯一。它像一行记录，适合存对象的属性：

```bash
HSET teacher:10001 name mark age 30 sex 1
HGET teacher:10001 name
HGETALL teacher:10001
HINCRBY teacher:10001 age 1
HLEN teacher:10001
```

`HGETALL` 会返回所有 field-value，大 hash 上要小心（O(n) 且阻塞），线上用 `HSCAN` 渐进遍历。`HMSET` 从 Redis 4.0 起已废弃，直接用 `HSET` 传多个 field-value 即可。

小 hash 用 listpack 存，field 多了或某个 value 太长会转成 hashtable。典型场景：对象属性、购物车、商品详情。

### 2.4 set：member 唯一的无序集合

set 里的 member 唯一、无序，支持交并差：

```bash
SADD teacher_set mark king darren
SMEMBERS teacher_set      # 顺序不保证
SCARD teacher_set
SISMEMBER teacher_set mark
SREM teacher_set darren
SPOP teacher_set [count]  # 随机弹出并删除
SRANDMEMBER teacher_set [count]  # 随机取，不删除
SINTER a b / SUNION a b / SDIFF a b
```

`SMEMBERS` 不保证顺序，需要有序输出得用 `SORT`，或者干脆改用 zset。`SPOP` 适合抽奖（抽中即移除），`SRANDMEMBER` 适合"展示幸运用户"（不删除）；`SRANDMEMBER` 传正数 count 返回不重复的成员，传负数 count 允许重复。

典型场景：去重、抽奖、共同关注（`SINTER`）、好友推荐（`SDIFF`）、标签系统。

### 2.5 zset：score 排序 + member 唯一

zset 的每个元素是 `member + score`：member 唯一，score 是浮点数；按 score 从小到大排序，**score 相同按 member 的字典序排**。重复 `ZADD` 同一个 member 会更新它的 score，而不是新增元素。

```bash
ZADD teacher_rank 98 mark 99 darren 100 king
ZRANGE teacher_rank 0 -1 WITHSCORES
ZREVRANGE teacher_rank 0 9 WITHSCORES   # 排行榜前 10
ZRANK teacher_rank mark                 # 0 基排名
ZSCORE teacher_rank mark
ZINCRBY teacher_rank 1 mark             # 加分
ZCOUNT teacher_rank 90 100              # 分数区间计数
ZREM teacher_rank darren
ZPOPMIN teacher_rank                    # 弹出分数最小的元素
```

典型场景：排行榜、延迟队列（score 存执行时间戳）、滑动窗口限流（score 存请求时间戳）。

> 五种类型其实就是五种访问模式：按 key 精确读写用 string/hash，按顺序两头进出用 list，去重和集合运算用 set，按分数排序用 zset。**选类型，就是选"数据怎么被访问"。**

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222195724747.png" alt="" width="880" data-align="center" />

---

## 三、从命令到底层编码：一条 value 的"变形记"

同样一条 `SET k v`，`OBJECT ENCODING` 可能返回 `int`、`embstr` 或 `raw`；同样一个 hash，可能是 `listpack` 或 `hashtable`。这不是实现细节，而是 Redis 在**内存占用**和**访问速度**之间做的自动换挡。

### 3.1 两条原则：小数据省空间，大数据换速度

- 数据量少时，查找慢一点无所谓（n 很小，O(n) 也能接受），但**内存要省**——用连续内存的紧凑结构（embstr、listpack、intset）。
- 数据量多时，O(n) 不能忍，必须换成 O(1) 或 O(log n) 的结构（hashtable、skiplist、quicklist），代价是多花一些指针和元数据。

Redis 7.0 的默认阈值如下（都可以在 `redis.conf` 里调）：

| 类型 | 小数据编码 | 升级条件（默认） | 大数据编码 |
|---|---|---|---|
| string | `int` / `embstr` | 整数且 ≤20 字符 → `int`；长度 ≤44 字节 → `embstr` | `raw` |
| list | `quicklist` | 始终是 quicklist；节点内是 listpack（≤6.2 为 ziplist） | `quicklist` |
| hash | `listpack` | field 数 ≤512，且每个 field/value 长度 ≤64 字节 | `hashtable` |
| set | `intset` | 全部是整数，且元素数 ≤512 | `hashtable` |
| zset | `listpack` | 元素数 ≤128，且每个 member 长度 ≤64 字节 | `skiplist`（跳表 + 字典） |

两个容易混淆的点：

1. 这些是**默认值**，不是写死的常数。`hash-max-listpack-entries`、`hash-max-listpack-value`、`set-max-intset-entries`、`zset-max-listpack-entries`、`zset-max-listpack-value` 都能改。
2. Redis 7.0 起，小集合的紧凑编码从 **ziplist 换成了 listpack**，配置名也从 `*-ziplist-*` 改成 `*-listpack-*`。在 6.2 上执行同样的命令，`OBJECT ENCODING` 会显示 `ziplist`；7.0 上显示 `listpack`。逻辑是一样的，只是底层结构升级了。

### 3.2 string 的三种编码与 44 字节的由来

**int**：如果 value 能解析成 64 位有符号整数（长度不超过 20 个字符），Redis 直接把数值存在对象指针 `ptr` 里，不再单独分配内存。`INCR` 之后仍然是 `int`。

**embstr**：长度不超过 44 字节的字符串。`robj`（对象头）和 SDS（字符串头 + 内容）放在**同一次内存分配**里，连续存放，读取时缓存局部性好。它是只读的——任何修改（`APPEND`、`SETRANGE`）都会先转成 `raw`。

**raw**：超过 44 字节的字符串，或者由 `embstr` 修改而来的字符串。`robj` 和 SDS 是两次独立分配，SDS 按需扩容。

为什么偏偏是 44？因为要卡在 **64 字节**这个 jemalloc 的 size class（也刚好是一个 cache line）里：

```text
robj(16B) + sdshdr8(3B) + buf(≤44B) + '\0'(1B) = 64B
```

- `robj` 16 字节：type（4 bit）+ encoding（4 bit）+ lru（24 bit）+ refcount（4B）+ ptr（8B）；
- `sdshdr8` 3 字节：`len` 1B + `alloc` 1B + `flags` 1B；
- 末尾 `\0` 1 字节。

45 字节的字符串总长就变成 65 字节，要跨到下一个 size class（80 字节），白白浪费 15 字节。所以 44 是"刚好塞满 64 字节"的边界。

> 有些笔记写成"SDS 头占 18B（len 8 + alloc 8 + flags 1 + `\0` 1）"，再把 44 说成"剩余 46B 里取 44B"——这是把 `sdshdr64` 的 8+8+1 套到了 `embstr` 上。`embstr` 用的是 `sdshdr8`，头只有 3 字节；`16 + 3 + 44 + 1 = 64` 才是它真正的来历。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222195719971.png" alt="" width="940" data-align="center" />

SDS 的扩容策略也顺带说一下：追加后长度**小于 1MB 时翻倍扩容**，**大于等于 1MB 时每次多给 1MB**，上限 512MB。小字符串翻倍是为了摊薄分配次数；大字符串还翻倍就太浪费，改成线性增长。

### 3.3 小集合：listpack 与 intset

**ziplist（≤6.2）**：一整块连续内存，每个 entry 由 `prevlen`、`encoding`、`content` 组成，没有指针，极其省内存。代价是查找要顺着走（O(n)），而且插入/删除时如果 `prevlen` 从 1 字节变成 5 字节，会引发后续节点的**连锁更新**。

**listpack（7.0+）**：同样是连续内存，但每个 entry 只记录自己的长度（`encoding` + `data` + `backlen`），不再存前一个节点的长度，从根上消除了连锁更新。它用在 hash/zset 的小数据编码，以及 quicklist 的节点里。

**intset**：有序的整数数组，支持 `int16`/`int32`/`int64` 三种编码，需要时自动升级。查找用二分，O(log n)；插入要移动元素，O(n)。一旦加入非整数元素，或者元素数超过 512，就转成 hashtable。

**quicklist**：外层双向链表，内层每个节点是一个 listpack。链表保证头尾操作 O(1)，listpack 保证每个节点内内存紧凑；节点大小由 `list-max-listpack-size` 控制（默认 -2，约 8KB 一个节点）。

### 3.4 大集合：dict 与 skiplist

**dict（哈希表）** 是全局 key 空间和 hash/set 大编码的底座：

- 哈希函数：SipHash-1-2（Redis 4.0 起，之前是 MurmurHash2），每个进程带随机 seed，防止被构造碰撞攻击；
- 索引：桶数组长度永远是 2 的幂，**用 `hash & (size - 1)` 取下标**，不是取余；
- 冲突：拉链法，每个桶挂一条链表；
- 扩容：正常路径下，当 `used >= size` 时容量翻倍到下一个 2 的幂（装填因子回到 ≤ 0.5）；如果 `used / size > 5`（`dict_force_resize_ratio`），即使处于 RDB 持久化等禁止扩容的窗口也会强制扩容；当 `used / size < 0.1` 时缩容；
- **渐进式 rehash**：扩容不是一次性搬完。Redis 同时保留 `ht[0]`（旧表）和 `ht[1]`（新表），用 `rehashidx` 记录当前搬到哪个桶；每次增删改查顺手迁一个桶，查找时先查 `ht[0]` 再查 `ht[1]`，全部搬完 `rehashidx` 置 -1。这样把"一次性 O(n) 卡顿"摊成了"每次 O(1) 的小步"。

> 笔记里"通过取余确定索引位置""数组长度为恰好大于元素个数的 2ⁿ 次幂"这两句都不够准确：索引是位与 `hash & (size-1)`，容量始终是 2 的幂；而且 rehash 是渐进的，不是停机搬家。

**skiplist（跳表）** 是 zset 大编码的有序索引：在有序链表上给每个节点随机加层级（每层晋升概率约 1/4），查找时从最高层开始"跳"，期望 O(log n)，范围查询 O(log n + m)。它比红黑树好写好调，范围查询也更自然。

zset 的 `skiplist` 编码其实是**两个结构一起用**：

- `dict`：member → score，`ZSCORE` 是 O(1)，判断成员是否存在也是 O(1)；
- `skiplist`：按 `(score, member)` 排序，`ZRANGE`、`ZRANK` 靠它，O(log n)。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222200242617.png" alt="" width="900" data-align="center" />

### 3.5 编码转换是单向的

小编码一旦升级成大编码，**不会自动降级**。比如：

```bash
127.0.0.1:6379> SADD ds 1 2 3
(integer) 3
127.0.0.1:6379> OBJECT ENCODING ds
"intset"
127.0.0.1:6379> SADD ds hello
(integer) 1
127.0.0.1:6379> OBJECT ENCODING ds
"hashtable"
127.0.0.1:6379> SREM ds hello
(integer) 1
127.0.0.1:6379> OBJECT ENCODING ds
"hashtable"
```

删掉非整数元素后，set 还是 `hashtable`，不会退回 `intset`；但 `TYPE ds` 仍然是 `set`。想回到紧凑编码，只能把 key 删了重建。

> 所以，`OBJECT ENCODING` 是观察 Redis 内存行为的 X 光片：它告诉你这个 value 现在是"紧凑存储"还是"性能结构"，以及它有没有跨过阈值。

---

## 四、SDS：Redis 为什么不用 C 字符串

### 4.1 C 字符串的三个硬伤

C 字符串以 `\0` 结尾，这带来三个问题：

1. **求长度是 O(n)**：`strlen` 要一路扫到 `\0`；
2. **不二进制安全**：内容里出现 `\0` 就被截断，存不了图片、压缩数据、二进制协议；
3. **追加低效**：每次 `append` 都可能要重新 `malloc` + 拷贝，频繁追加会退化成 O(n²)，还容易缓冲区溢出。

Redis 需要的是：O(1) 取长度、二进制安全、追加有预分配、还能兼容 C 字符串函数。这就是 SDS（Simple Dynamic String）。

### 4.2 sdshdr 家族：把元数据放在数据前面

Redis 的 `sds` 类型定义是 `typedef char *sds;`，它指向字符内容本身，**头部藏在 `buf` 前面**。头部有五种类型：

```c
struct __attribute__ ((__packed__)) sdshdr8 {
    uint8_t len;          // 已用长度
    uint8_t alloc;        // 分配的总容量（不含头部和末尾 '\0'）
    unsigned char flags;  // 低 3 位是类型，高 5 位保留
    char buf[];           // 柔性数组：实际内容
};
```

- `sdshdr8` / `sdshdr16` / `sdshdr32` / `sdshdr64` 的字段一样，只是 `len`/`alloc` 的宽度不同，按字符串长度选用，避免"短字符串背一个 8 字节长度"的浪费；
- `sdshdr5` 没有 `len`/`alloc`，长度直接存在 `flags` 的高 5 位（最大 31），但普通字符串已经不用它，保留定义只是文档性质；
- `flags` 就在 `buf` 前面，所以拿到 `sds` 指针后，`s[-1]` 就是 `flags`；
- `buf` 末尾永远补一个 `\0`，所以 SDS 可以直接传给 `strlen`、`strcpy` 等 C 函数；但取长度用的是 `len`，所以中间出现 `\0` 也不影响。

取长度的逻辑（简化版）：

```c
unsigned char flags = s[-1];
switch (flags & SDS_TYPE_MASK) {          // SDS_TYPE_MASK = 7
case SDS_TYPE_8: {
    struct sdshdr8 *sh = (struct sdshdr8 *)(s - sizeof(struct sdshdr8));
    return sh->len;
}
/* SDS_TYPE_16 / 32 / 64 同理 */
}
```

`alloc - len` 就是剩余可用空间（`sdsavail`）；追加时如果可用空间够，直接拷贝，不用重新分配。

### 4.3 柔性数组：一次 malloc，一次 free

`char buf[];` 是 C99 的**柔性数组**，它有几个特征：

- 必须定义在结构体内部，且必须是最后一个成员；
- 结构体不能只有柔性数组，至少还要有一个其他成员；
- `sizeof(struct)` 在编译期计算，**不包含**柔性数组的长度；
- 分配时用 `malloc(sizeof(struct) + 数据长度 + 1)`，一次分配同时拿到头部和内容；
- 释放时 `free(结构体指针)` 一次释放全部。

下面这段代码可以真编译真运行（`gcc -O2 -Wall -Wextra` 无警告）：

```c
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

struct __attribute__((packed)) sdshdr8 {
    uint8_t len;
    uint8_t alloc;
    unsigned char flags;
    char buf[];
};

#define SDS_TYPE_8 1
#define SDS_TYPE_MASK 7

static size_t demo_sdslen(const char *s) {
    unsigned char flags = (unsigned char)s[-1];
    switch (flags & SDS_TYPE_MASK) {
    case SDS_TYPE_8: {
        struct sdshdr8 *sh = (struct sdshdr8 *)(s - sizeof(struct sdshdr8));
        return sh->len;
    }
    default:
        return 0; /* 其他类型省略 */
    }
}

int main(void) {
    const char *src = "mark";
    size_t len = strlen(src);
    struct sdshdr8 *sh = malloc(sizeof(*sh) + len + 1);
    if (sh == NULL) return 1;
    sh->len = (uint8_t)len;
    sh->alloc = (uint8_t)len;
    sh->flags = SDS_TYPE_8;
    memcpy(sh->buf, src, len);
    sh->buf[len] = '\0';

    char *sds = sh->buf; /* sds 就是指向 buf 的指针 */
    printf("sizeof(struct sdshdr8) = %zu\n", sizeof(*sh));
    printf("sds = %s, len = %zu, alloc = %u, flags = %u\n",
           sds, demo_sdslen(sds), sh->alloc, sh->flags);
    printf("sds[-1] & 7 = %u\n", (unsigned char)sds[-1] & SDS_TYPE_MASK);

    free(sh); /* 一次 free 释放头 + 数据 */
    return 0;
}
```

在 Redis 7.0.15 同款环境（Ubuntu 24.04，gcc 13.3）上的输出：

```text
sizeof(struct sdshdr8) = 3
sds = mark, len = 4, alloc = 4, flags = 1
sds[-1] & 7 = 1
```

`sizeof` 是 3，说明 `buf[]` 确实没算进结构体大小；`sds[-1]` 取到 `flags=1`，说明头部就贴在内容前面。如果改成"结构体里放一个 `char *buf` 指针"的写法，每个字符串要多 8 字节指针，还要多一次 `malloc`/`free`，局部性也更差。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222195713948.png" alt="" width="900" data-align="center" />

### 4.4 一次 append 与内存分配路径

SDS 追加时走 `sdsMakeRoomFor`，逻辑大致是：

```text
avail = alloc - len
如果 avail >= addlen：直接返回，不分配
newlen = len + addlen
如果 newlen < 1MB：newlen *= 2
否则：newlen += 1MB
按 newlen 重新分配，更新 alloc
```

预分配的意义是把"每次追加都分配"摊成"偶尔分配一次"，让追加的均摊复杂度变成 O(1)。

至于底层分配器，以笔记里提到的 glibc `malloc` 为例：默认情况下，≤128KB 的块从堆（`brk`）上分配，`glibc` 用内存池/arena 减少系统调用；>128KB 的块用 `mmap` 单独映射，`free` 时 `munmap` 还给操作系统。注意 **128KB 是默认的 `M_MMAP_THRESHOLD`，不是永远不变**：glibc 会根据释放的 mmap 块动态上调这个阈值（64 位系统最高可到 32MB）。Redis 官方 Linux 构建默认用 jemalloc，按 size class 分配，思路上也是"小块走缓存池、大块单独映射"。

> 所以，SDS 不是一个"更高级的字符串"，而是**把长度、容量、类型标志和内容放进同一块内存**，用一次分配换来 O(1) 长度、二进制安全和追加性能。

---

## 五、命令语义里的三个原子性设计

单线程保证"一条命令原子执行"，但命令**怎么设计**，决定了它能不能把常见的并发问题收进一条命令里。下面三个例子最能体现这种思路。

### 5.1 INCR：把"读-改-写"压成一条命令

先看最朴素的计数器写法：

```text
GET counter   → 100
客户端 +1
SET counter 101
```

两次 RTT 不说，中间还可能插进别的客户端的 `SET`，导致计数丢失。Redis 的 `INCR` 把"读、加一、写回"合成一条命令，返回**递增后的新值**：

```bash
127.0.0.1:6379> DEL counter
(integer) 0
127.0.0.1:6379> INCR counter
(integer) 1
127.0.0.1:6379> GET counter
"1"
127.0.0.1:6379> OBJECT ENCODING counter
"int"
127.0.0.1:6379> INCRBY counter 100
(integer) 101
127.0.0.1:6379> DECR counter
(integer) 100
127.0.0.1:6379> DECRBY counter 10
(integer) 90
```

几个细节：

- key 不存在时按 0 处理，`INCR` 后变成 1，并自动创建 key；
- 值必须是 64 位有符号整数，否则报 `ERR value is not an integer or out of range`；
- 溢出会报 `ERR increment or decrement would overflow`；
- 返回新值而不是 `OK`，省掉一次 `GET`，也避免"拿到返回值之前又被别人改了"。

```bash
127.0.0.1:6379> SET notint abc
OK
127.0.0.1:6379> INCR notint
(error) ERR value is not an integer or out of range
127.0.0.1:6379> SET big 9223372036854775807
OK
127.0.0.1:6379> INCR big
(error) ERR increment or decrement would overflow
```

边界也要说清楚：`INCR` 是原子，但**不是幂等**的。如果客户端发出 `INCR` 后网络超时，命令可能已经执行成功，重试就会多加一次。对计数精度敏感的场景，要么用 Lua 把"业务键 + 请求 ID"做成幂等，要么用数据库的唯一约束兜底。

> 所以，`INCR` 返回新值不是为了"好看"，而是**把读改写收进一次 RTT、一个原子操作**，这是 Redis 命令设计里反复出现的手法。

### 5.2 SETNX 与分布式锁：从"能锁"到"锁得对"

`SETNX key value`（SET if Not eXists）只在 key 不存在时设置，返回 1 表示成功、0 表示失败。用它做锁很自然：

```text
加锁：SETNX lock:order uuid   → 1 成功，0 已被占
解锁：DEL lock:order
```

只有一个客户端能 `SETNX` 成功，看起来就实现了互斥。但它离"能上生产"还差四步：

**第一步：加过期，防止持锁者崩溃后死锁。** 如果客户端 `SETNX` 成功后进程挂了，锁永远不会释放。正确做法是用一条 `SET` 命令同时带上 `NX` 和过期时间：

```bash
127.0.0.1:6379> SET lock:order uuid-1 NX PX 30000
OK
127.0.0.1:6379> SET lock:order uuid-2 NX PX 30000
(nil)
127.0.0.1:6379> PTTL lock:order
(integer) 29990
```

不要写成 `SETNX` 成功后再 `EXPIRE` 两条命令——中间崩溃，锁还是没有过期时间。

**第二步：解锁要原子校验持有者。** 如果直接 `DEL`，锁过期后别的客户端重新拿到了锁，原客户端醒来一 `DEL`，就把别人的锁删了。常见写法是先 `GET` 比对 UUID 再 `DEL`，但这两条命令之间同样有竞态：比对通过后、`DEL` 之前，锁可能刚好过期并被别人抢走。正确做法是把"比对 + 删除"写进 Lua：

```lua
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
```

```bash
127.0.0.1:6379> EVAL "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end" 1 lock:order uuid-2
(integer) 0
127.0.0.1:6379> EVAL "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end" 1 lock:order uuid-1
(integer) 1
```

**第三步：业务超时怎么办。** 锁 30 秒过期，业务跑了 40 秒：第 30 秒锁自动释放，第二个客户端进来，两个客户端同时在改同一份数据。常见解法是"看门狗"续期（Redisson 默认每 10 秒把锁续到 30 秒），或者在下游存储做 **fencing token**（带一个递增的锁版本号，旧持有者的写请求被拒绝）。看门狗只能降低概率，不能根除 GC 停顿、网络分区带来的超时。

**第四步：主从切换与强一致。** 主节点加锁成功后还没同步给从节点就宕机，从节点升主，锁"消失"了。Redlock 用多个独立主节点加多数派来降低这个风险，但它对时钟漂移、进程暂停仍然敏感，业界有争议。如果业务要求"绝对不能同时持有"，用 etcd（lease + revision）或 ZooKeeper（临时顺序节点）更稳；Redis 锁更适合"高性能、小概率出问题可接受"的场景。

另外，`SETNX` 实现的锁是**非公平锁**：没有排队机制，释放后所有等待者一起抢，可能有人一直抢不到。需要公平锁得用队列（Redisson 的 `RedissonFairLock` 基于 list/zset 实现）。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222195704170.png" alt="" width="800" data-align="center" />

> 所以，一把"锁得对"的分布式锁 = **一条命令加锁（SET NX PX）+ 过期兜底 + Lua 原子校验解锁 + 续期与容错**；少任何一环，都只是"看起来能锁"。

### 5.3 位运算：用 1 个 bit 记一天

string 是字节串，所以可以按位操作：

```bash
SETBIT key offset 1      # 把第 offset 位设为 1，返回旧值
GETBIT key offset        # 返回该位
BITCOUNT key [start end] # 统计 1 的个数
```

`offset` 从 0 开始，按字节从**最高位**往最低位数；没设置过的位默认是 0；`offset` 最大是 2³²-1（对应 512MB 的字符串）。

签到场景：一个用户一个月一个 key，第 `d` 天对应 `offset = d - 1`。下面 `offset 1` 表示这个月的第 2 天：

```bash
127.0.0.1:6379> SETBIT sign:10001:202612 1 1
(integer) 0
127.0.0.1:6379> GETBIT sign:10001:202612 1
(integer) 1
127.0.0.1:6379> GETBIT sign:10001:202612 3
(integer) 0
127.0.0.1:6379> BITCOUNT sign:10001:202612
(integer) 1
```

31 天只需要 4 个字节；如果用 set 存 31 个"第几天"，光 member 的 SDS 和哈希表开销就远远不止。类似的还有在线状态、权限位、布隆过滤器（RedisBloom 模块）。注意 `BITCOUNT` 全量统计是 O(n)，大 key 上用区间参数，或者改用 HyperLogLog 做基数统计。

> 所以，bitmap 的本质是"把 string 当位数组用"，用**位寻址**换空间：适合"每个元素只有 0/1 状态、且下标连续"的场景。

### 5.4 过期：TTL 不是定时器

设置过期的方式：

```bash
EXPIRE key seconds       # 秒
PEXPIRE key milliseconds # 毫秒
EXPIREAT key timestamp   # 秒级时间戳
PXAT key timestamp-ms
SET key value EX 60 / PX 60000
TTL key / PTTL key       # 剩余秒 / 毫秒；-1 没设置过期，-2 key 不存在
```

Redis 删除过期 key 用两种策略配合：

- **惰性删除**：访问 key 时检查过期时间，过期就删掉并返回 `nil`；
- **定期删除**：`serverCron` 每 100ms 从带过期时间的 key 里抽样 20 个，删掉过期的；如果过期比例超过 25%，就继续抽样，直到比例降下来或达到时间上限。

所以"过期"不等于"到点立刻释放内存"：一个从不被访问的过期 key，可能要等到定期抽样才被清掉。另外：

- 从节点不主动删过期 key，等主节点同步 `DEL`；读到过期 key 时按主节点时钟判断，返回 `nil`；
- AOF 会在 key 过期后追加 `DEL`/`UNLINK`；RDB 保存时会跳过已过期的 key，加载时也会丢弃过期数据；
- `DEL` 大 key 是同步释放内存，会阻塞；Redis 4.0 起可以用 `UNLINK` 异步释放；
- `SET` 会清掉 key 上原有的 TTL（除非带 `KEEPTTL`），`INCR`、`LPUSH` 等修改命令不会清 TTL。

> 所以，TTL 是"逻辑上过期 + 惰性/定期两种清理"，不是给每个 key 配了一个定时器；而且注意单位：`EXPIRE`/`TTL` 是秒，`PEXPIRE`/`PTTL`/`PX` 是毫秒，不是"所有时间参数都以秒为单位"。

---

## 六、四种集合类型的命令与场景

理解了类型和编码，命令就只是"访问模式"的 API 了。下面把 list、hash、set、zset 的常用命令和落地场景过一遍，输出都来自 Redis 7.0.15 的实测。

### 6.1 list：从 LPUSH 到固定窗口

```bash
127.0.0.1:6379> DEL teachers
127.0.0.1:6379> LPUSH teachers mark darren king
(integer) 3
127.0.0.1:6379> LRANGE teachers 0 -1
1) "king"
2) "darren"
3) "mark"
127.0.0.1:6379> RPUSH teachers lucy
(integer) 4
127.0.0.1:6379> LRANGE teachers 0 -1
1) "king"
2) "darren"
3) "mark"
4) "lucy"
```

`LPUSH` 是逐个从左侧插入，所以 `mark darren king` 插完顺序是 `king darren mark`；`LRANGE 0 -1` 的 `-1` 表示最后一个元素，`0 -1` 就是全部。注意 `LRANGE 0 -1` 是 O(n)，大 list 上不要随便全量取，用 `LRANGE key 0 99` 限制数量。

**固定窗口**：只保留最近 50 条记录，`LPUSH` 后立刻 `LTRIM`：

```bash
# 循环插入 60 条，最新的在左边
for i in $(seq 1 60); do redis-cli --raw lpush records "r$i" >/dev/null; done
redis-cli --raw ltrim records 0 49
redis-cli --raw llen records     # 50
redis-cli --raw lindex records 0  # r60
redis-cli --raw lindex records 49 # r11
```

输出依次是 `OK`、`50`、`r60`、`r11`。新数据在左，`LTRIM 0 49` 只留前 50 个，最旧的 `r1`～`r10` 被裁掉。

**阻塞队列**：`BLPOP key timeout` 在 list 为空时阻塞，直到有元素或超时；返回 `[key, value]`，超时返回 `nil`。`BRPOPLPUSH`/`LMOVE` 可以把弹出的元素原子地移到另一个 list，做"处理中队列"。但 list 做消息队列没有 ack，消费者弹出后崩溃，消息就丢了；要可靠投递，用 Stream（消费者组 + ack）或 Kafka/RabbitMQ。

list 为空后 key 会自动删除；栈（同侧进出）和队列（异侧进出）都只是 `LPUSH`/`RPUSH` 与 `LPOP`/`RPOP` 的组合。

### 6.2 hash：对象属性的天然容器

```bash
127.0.0.1:6379> DEL teacher:10001
127.0.0.1:6379> HSET teacher:10001 name mark age 30 sex 1
(integer) 3
127.0.0.1:6379> OBJECT ENCODING teacher:10001
"listpack"
127.0.0.1:6379> HGETALL teacher:10001
1) "name"
2) "mark"
3) "age"
4) "30"
5) "sex"
6) "1"
127.0.0.1:6379> HINCRBY teacher:10001 age 1
(integer) 31
127.0.0.1:6379> HLEN teacher:10001
(integer) 3
```

当 field 数超过 512，或某个 field/value 超过 64 字节，编码会变成 `hashtable`（实测 `HSET teacher:10001 f65 <65 字节>` 后立刻升级）。大 hash 的 `HGETALL`、`HKEYS`、`HVALS` 都是 O(n)，线上用 `HSCAN key cursor MATCH pattern COUNT 100` 分批遍历。

**对象存储：JSON 字符串 vs hash**

| 方式 | 写法 | 适合 | 不适合 |
|---|---|---|---|
| JSON 字符串 | `SET user:10001 '{"name":"mark","age":30}'` | 整对象读写、字段嵌套、结构复杂 | 只改一个字段也要读改写整个 JSON |
| hash | `HSET user:10001 name mark age 30` | 按字段读写、字段级增减（`HINCRBY`） | 嵌套结构、需要整体序列化 |

**购物车**：`cart:10001` 用 hash 存 `商品ID → 数量`，`HINCRBY cart:10001 2001 1` 加购，`HGETALL` 拿全部；如果需要"最近添加排在前面"，再配一个 zset `cart:recent:10001`，score 存添加时间戳，member 存商品 ID。hash 管数量，zset 管顺序，比"list 存 ID 序列 + hash 存属性"少维护一份一致性。

### 6.3 set：唯一性与集合运算

```bash
127.0.0.1:6379> DEL teacher_set
127.0.0.1:6379> SADD teacher_set mark king darren
(integer) 3
127.0.0.1:6379> SMEMBERS teacher_set
1) "mark"
2) "darren"
3) "king"
127.0.0.1:6379> OBJECT ENCODING teacher_set
"hashtable"
127.0.0.1:6379> SCARD teacher_set
(integer) 3
```

`SMEMBERS` 的顺序不保证（这次跑出来是 `mark darren king`，换一次可能是别的顺序）；要顺序就 `SORT teacher_set`。纯整数的 set 在元素数 ≤512 时是 `intset`，加入字符串或超过 512 个就变成 `hashtable`。

集合运算：

```bash
127.0.0.1:6379> SADD a 1 2 3
127.0.0.1:6379> SADD b 2 3 4
127.0.0.1:6379> SINTER a b      # 交集：2 3
127.0.0.1:6379> SDIFF a b       # 差集（a 有 b 无）：1
127.0.0.1:6379> SUNION a b      # 并集：1 2 3 4
```

**抽奖**：把工号 `SADD lottery 1001 1002 ...`（自动去重）；一等奖 `SPOP lottery 1`，二等奖 `SPOP lottery 3`，三等奖 `SPOP lottery 4`。`SPOP` 弹出即删除，不会重复中奖；`SRANDMEMBER` 只取不删，适合"抽中但保留资格"的场景。

**社交关系**：`SINTER user:1:follow user:2:follow` 是共同关注；`SDIFF user:1:follow user:2:follow` 是"我关注了他没关注"的推荐候选；`SUNION` 可以合并多个来源的关注列表。集合运算的复杂度跟集合大小相关，大集合上慎用 `SINTERSTORE` 之类的写操作。

### 6.4 zset：排行榜、延迟队列、滑动窗口

**排行榜**：`ZINCRBY` 加分，`ZREVRANGE` 取前 N：

```bash
127.0.0.1:6379> DEL teacher_rank
127.0.0.1:6379> ZADD teacher_rank 98 mark 99 darren 100 king
(integer) 3
127.0.0.1:6379> ZRANGE teacher_rank 0 -1 WITHSCORES
1) "mark"
2) "98"
3) "darren"
4) "99"
5) "king"
6) "100"
127.0.0.1:6379> ZADD teacher_rank 101 mark
(integer) 0
127.0.0.1:6379> ZRANGE teacher_rank 0 -1 WITHSCORES
1) "darren"
2) "99"
3) "king"
4) "100"
5) "mark"
6) "101"
127.0.0.1:6379> ZRANK teacher_rank mark
(integer) 2
```

重复 `ZADD` 同一个 member 返回 0（没有新增元素），但 score 从 98 更新成了 101，排名也重新排了。score 相同的元素按 member 字典序排（`ZADD zt 10 b 10 a 10 c` → `a b c`）。生产里取 TOP 10 用 `ZREVRANGE leaderboard 0 9 WITHSCORES`，6.2+ 也可以用 `ZRANGE leaderboard 0 9 REV WITHSCORES`。

**延迟队列**：把任务的执行时间戳存成 score，消费者取 `score <= now` 的任务。问题在于"取任务"和"删任务"必须是原子的，否则两个消费者会拿到同一个任务：

```lua
-- KEYS[1] = 队列 key；ARGV[1] = 当前时间戳；ARGV[2] = 最多取几个
local jobs = redis.call("zrangebyscore", KEYS[1], "-inf", ARGV[1], "LIMIT", 0, ARGV[2])
if #jobs == 0 then
    return nil
end
redis.call("zrem", KEYS[1], unpack(jobs))
return jobs
```

把脚本存成 `delay.lua`，实测：

```bash
redis-cli --raw zadd delay:queue 100 taskA 200 taskB 300 taskC
redis-cli --raw eval "$(cat delay.lua)" 1 delay:queue 150 10   # taskA
redis-cli --raw eval "$(cat delay.lua)" 1 delay:queue 250 10   # taskB
redis-cli --raw zrange delay:queue 0 -1                        # taskC
```

即使有多个消费者并发 `EVAL`，Lua 脚本在 Redis 里也是单线程原子执行的，同一个任务不会被取两次。但"取出后消费者崩溃"仍会丢任务，所以这只能算"最多一次"的简化版；要做到"至少一次"，得配确认队列（处理中队列 + ack）或改用专门的消息队列。

**滑动窗口限流**：用 zset 记录窗口内每个请求的时间戳，member 用"时间戳 + 随机数/请求 ID"保证不重复：

```lua
-- KEYS[1] = 限流 key；ARGV[1] = now(ms)；ARGV[2] = 窗口(ms)；ARGV[3] = 上限；ARGV[4] = 请求唯一 ID
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
redis.call("zremrangebyscore", KEYS[1], 0, now - window)  -- 清掉窗口外的
local n = redis.call("zcard", KEYS[1])
if n >= limit then
    return 0
end
redis.call("zadd", KEYS[1], now, ARGV[4])
redis.call("pexpire", KEYS[1], window)
return 1
```

实测 limit=3 时连续 4 次请求返回 `1 1 1 0`，最后 `ZCARD` 是 3。如果 member 只用时间戳，同一毫秒的多个请求会互相覆盖，计数会偏小，所以一定要带唯一后缀。这个方案精确、可追溯，但每个请求占一个 zset 元素，窗口大、QPS 高时内存开销不小；更省内存的是令牌桶/漏桶（可以用 Lua 在 Redis 里实现，或者在网关本地做）。

**一个常见错误**：`ZADD` **没有 `EX` 参数**。想给 zset 设置过期时间，得用 `EXPIRE`/`PEXPIRE`：

```bash
127.0.0.1:6379> ZADD teacher_rank EX 10 a
(error) ERR syntax error
127.0.0.1:6379> EXPIRE teacher_rank 10
(integer) 1
```

`SET` 才有 `EX`/`PX` 选项（`GETEX` 也有，但那是"读的时候顺带改过期时间"）；`ZADD` 的选项是 `NX`/`XX`/`GT`/`LT`/`CH`/`INCR`。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222195729500.png" alt="" width="940" data-align="center" />

> 所以，zset 的三个场景本质是同一件事：**用 score 表示"排序依据"**——排行榜里是分数，延迟队列里是执行时间，限流里是请求时间；再用 `ZRANGE`/`ZCOUNT`/`ZREMRANGEBYSCORE` 这些按 score 范围操作的命令把业务逻辑拼出来。

---

## 七、key 怎么设计，以及几个能落地的应用

### 7.1 key 设计：冒号分层，但别迷信"一个功能一个 key"

推荐的写法是 `业务:对象:ID:属性` 这种冒号分层：

```text
user:10001:profile
order:20261222:total
sign:10001:202612
cart:10001
lock:order:10001
```

好处是可读、避免冲突，客户端工具（如 redis-insight）还能按冒号自动折叠成树状。几条经验：

- **key 要有意义、长度适中**。key 本身也是 SDS，每个 key 都有 `robj` + `sdshdr` + 哈希表桶的开销；几百万个超长 key 会白吃很多内存。
- **"一个功能一个 key"不是铁律**。笔记里这句话要打个折扣：一个 key 拆不拆，看**访问模式、value 大小、过期策略和热点**。比如一个用户一个 hash 存属性没问题，但一个用户一个 list 存全部历史动态就可能变成大 key，需要按时间分片或 `LTRIM` 截断；计数器按天一个 key（`counter:20261222`）比所有天挤在一个 hash 里更容易过期。
- **大 key 要拆**：经验上 string 超过 10MB、集合元素超过 5000 个就该警惕。大 key 的 `DEL`、`HGETALL`、`LRANGE 0 -1` 都会阻塞单线程；拆成多个小 key，或者用 `HSCAN`/`SSCAN`/`ZSCAN` 分批读，删除用 `UNLINK`。
- **热 key 要散**：单个 key 的 QPS 打到单核上限，可以在 key 后加后缀拆成 N 份，或者加本地缓存/读从库。
- **不要用 `KEYS *`**：O(n) 遍历整个库并阻塞所有请求，线上用 `SCAN cursor MATCH pattern COUNT 100`，循环到 cursor 回到 0（SCAN 可能返回重复元素，需要去重）。

### 7.2 应用速查

| 场景 | 类型 | key 示例 | 关键命令 |
|---|---|---|---|
| 计数器 / 分布式 ID | string | `id:order` | `INCR` / `INCRBY` |
| 对象属性 | hash | `user:10001` | `HSET` / `HGETALL` / `HINCRBY` |
| 最近 N 条记录 | list | `user:10001:feed` | `LPUSH` + `LTRIM` + `LRANGE` |
| 去重 / 标签 / 关注 | set | `user:10001:tags` | `SADD` / `SINTER` / `SDIFF` |
| 排行榜 | zset | `rank:202612` | `ZINCRBY` / `ZREVRANGE` |
| 延迟队列 | zset | `delay:order` | `ZADD` + Lua 原子取 |
| 滑动窗口限流 | zset | `limit:api:10001` | Lua：`ZREMRANGEBYSCORE` + `ZCARD` + `ZADD` |
| 签到 | string（bitmap） | `sign:10001:202612` | `SETBIT` / `GETBIT` / `BITCOUNT` |
| 分布式锁 | string | `lock:order:10001` | `SET NX PX` + Lua 校验删除 |
| 对象缓存 | string / hash | `user:10001:profile` | `SET EX` / `HSET` + `EXPIRE` |

> 所以，key 设计没有玄学：**先确定访问模式，再决定一个 key 里装多少东西、要不要过期、要不要拆**；冒号分层只是让命名可读、可折叠。

---

## 八、动手：编译、启动、观察编码

### 8.1 编译安装与启动

笔记里用 6.2 的源码镜像，学习没问题；想观察 listpack 就用 7.x。下面以 7.0 为例：

```bash
# 源码（笔记里的 gitee 镜像也可以，注意同步可能滞后）
git clone https://github.com/redis/redis.git -b 7.0
cd redis
make -j"$(nproc)"
sudo make PREFIX=/opt/redis install

# 准备配置
sudo mkdir -p /opt/redis/{conf,data,log}
sudo cp redis.conf /opt/redis/conf/redis.conf
```

`redis.conf` 里至少确认这几项：

```conf
bind 127.0.0.1
protected-mode yes
port 6379
daemonize yes
requirepass 123456
dir /opt/redis/data
logfile /opt/redis/log/redis.log
```

启动与连接：

```bash
/opt/redis/bin/redis-server /opt/redis/conf/redis.conf
ps aux | grep redis-server
/opt/redis/bin/redis-cli -h 127.0.0.1 -p 6379 -a 123456 --no-auth-warning ping
```

**不要习惯性地把密码写在 `-a` 后面**：命令行参数会出现在 `ps` 输出和 shell history 里。更稳妥的是用环境变量：

```bash
REDISCLI_AUTH=123456 /opt/redis/bin/redis-cli -h 127.0.0.1 -p 6379 ping
```

### 8.2 一轮验证：命令与编码

下面这段脚本在 Redis 7.0.15 上实际跑过，输出贴在后面（只保留关键部分）：

```bash
R="redis-cli --raw"
$R flushall >/dev/null

# string 编码边界
$R set k_int 1000 >/dev/null;      echo -n "k_int: ";      $R object encoding k_int
$R set k_short hello >/dev/null;   echo -n "k_short: ";    $R object encoding k_short
$R set k_44 "$(printf 'a%.0s' $(seq 1 44))" >/dev/null; echo -n "k_44: "; $R object encoding k_44
$R set k_45 "$(printf 'a%.0s' $(seq 1 45))" >/dev/null; echo -n "k_45: "; $R object encoding k_45
$R set k_bigint 99999999999999999999 >/dev/null; echo -n "k_bigint: "; $R object encoding k_bigint
$R append k_short " world" >/dev/null; echo -n "k_short after APPEND: "; $R object encoding k_short

# 集合编码阈值
$R del h >/dev/null; $R hset h f v >/dev/null; echo -n "hash 1 field: "; $R object encoding h
$R del z >/dev/null; for i in $(seq 1 129); do $R zadd z $i "m$i" >/dev/null; done
echo -n "zset 129 members: "; $R object encoding z
$R del s >/dev/null; $R sadd s 1 2 3 >/dev/null; echo -n "set 3 ints: "; $R object encoding s
$R sadd s hello >/dev/null; echo -n "set add str: "; $R object encoding s

# ZADD 没有 EX
$R zadd z EX 10 a
```

输出：

```text
k_int: int
k_short: embstr
k_44: embstr
k_45: raw
k_bigint: embstr
k_short after APPEND: raw
hash 1 field: listpack
zset 129 members: skiplist
set 3 ints: intset
set add str: hashtable
(error) ERR syntax error
```

几个值得注意的结果：

- 44 字节是 `embstr`，45 字节就是 `raw`，边界确实是 44；
- 20 位整数 `99999999999999999999` 超出 64 位有符号整数范围，所以不是 `int`，退而求其次用 `embstr`（长度 ≤44）；
- `embstr` 一旦 `APPEND` 就变 `raw`，因为要修改内容，必须换成可写的独立 SDS；
- zset 128 个元素是 `listpack`，129 个就变 `skiplist`；set 加入一个非整数就变 `hashtable`；
- `ZADD ... EX ...` 直接语法错误，过期要用 `EXPIRE`。

### 8.3 看一次 SDS 的柔性数组

把 4.3 节的 `sds_demo.c` 保存下来，编译运行：

```bash
gcc -O2 -Wall -Wextra -o sds_demo sds_demo.c && ./sds_demo
```

输出：

```text
sizeof(struct sdshdr8) = 3
sds = mark, len = 4, alloc = 4, flags = 1
sds[-1] & 7 = 1
```

这三个数字把 SDS 的核心说完了：头 3 字节、`sizeof` 不算 `buf`、`sds[-1]` 就是 `flags`。

> 所以，验证 Redis 的底层行为不需要读完整份源码：`OBJECT ENCODING` 看编码，阈值命令看转换，几行 C 代码看 SDS 布局，就能把"笔记上的结论"变成"自己跑出来的事实"。

---

## 九、边界与踩坑：Redis 不是"加了内存就万事大吉"

### 9.1 单线程的另一面：原子的是"一条命令"

单线程保证一条命令原子，但**多条命令的组合不原子**。下面这些都是经典的竞态：

- `GET` 判断再 `SET`：判断和写入之间可能被别人插队；
- `ZRANGEBYSCORE` 取任务再 `ZREM`：两个消费者可能拿到同一个任务；
- `GET` 比对锁持有者再 `DEL`：可能删掉别人的锁。

解决办法是把多条命令收进一个原子单元：Lua 脚本（推荐，能带逻辑）、`MULTI`/`EXEC`（事务，但不支持回滚，执行期间不能插入条件判断）、或者 `WATCH` 做乐观锁。注意 Lua 脚本执行期间会阻塞其他命令，脚本要短，不要在里面做循环大计算。

其他边界：

- **慢命令阻塞**：`KEYS *`、`FLUSHALL`、大 key 的 `HGETALL`/`LRANGE 0 -1`/`DEL`/`SORT`、大集合的 `SINTERSTORE`，都会让单线程停下来。用 `SCAN`/`HSCAN`/`SSCAN`/`ZSCAN`、`UNLINK`、限制 `LRANGE` 范围。
- **持久化与复制**：RDB 快照、AOF 追加；AOF `appendfsync everysec` 最多丢约 1 秒数据；主从复制是异步的，主库宕机切换从库可能丢最后一批写。对"锁"来说，这意味着主从切换可能丢锁。
- **内存上限**：`maxmemory` 要配，`maxmemory-policy` 要选（默认 `noeviction`，写满会报错；缓存场景常用 `allkeys-lru`/`allkeys-lfu`，只淘汰带 TTL 的 key 用 `volatile-*`）。
- **Cluster**：16384 个哈希槽，多 key 操作要求 key 在同一个槽（可以用 `{}` hash tag 强制同槽），跨槽事务不支持。
- **不是关系型数据库**：没有 JOIN、没有复杂查询、没有强事务；复杂检索还是交给 MySQL/ES，Redis 做缓存和高速访问层。

### 9.2 版本差异：6.2 和 7.x 别混着讲

| 版本 | 变化 | 对本文的影响 |
|---|---|---|
| 4.0 | `UNLINK` 异步删除；`HMSET` 标记废弃；模块系统 | 大 key 用 `UNLINK`；`HSET` 可传多个 field-value |
| 5.0 | Stream、`ZPOPMIN`/`ZPOPMAX` | 延迟队列可以用 `ZPOPMIN`；可靠消息队列用 Stream |
| 6.0 | 网络 I/O 线程（`io-threads`）、ACL、`KEEPTTL` | 命令执行仍是单线程；`SET ... KEEPTTL` 保留 TTL |
| 6.2 | `ZRANGE ... REV`/`BYSCORE`、`SET ... GET` | `ZREVRANGE` 仍可用但已不推荐 |
| 7.0 | **listpack 取代 ziplist**、配置名 `*-listpack-*`、多文件 AOF、`BITCOUNT ... BIT` | 6.2 上 `OBJECT ENCODING` 显示 `ziplist`，7.0 显示 `listpack` |
| 7.4 | 许可证改为 RSALv2 / SSPLv1 | 商用前留意许可证 |
| 8.0 | 增加 AGPLv3 许可选项 | 开源使用选 AGPLv3 即可 |

> 所以，看教程时先看它用的是哪个版本：笔记里写"压缩列表"没错，但在 7.0 上你要知道它已经叫 listpack 了；笔记里写"list 底层是双向链表或压缩列表"也没错，但更准确的说法是"quicklist：双向链表套 listpack"。

### 9.3 踩坑清单

按踩到的概率和痛苦程度排序：

1. **`ZADD key EX 10`**：以为 zset 能像 `SET` 一样带过期，结果直接 `ERR syntax error`；过期要用 `EXPIRE`/`PEXPIRE`。
2. **加锁用 `SETNX` + `EXPIRE` 两条命令**：中间崩溃就没有过期时间，锁死；用 `SET key val NX PX 30000` 一条命令。
3. **解锁用 `GET` 比对 + `DEL` 两条命令**：存在竞态，可能删掉别人的锁；用 Lua 把"比对 + 删除"变成原子操作。
4. **延迟队列用 `ZRANGEBYSCORE` + `ZREM` 两条命令**：多消费者会重复取到同一个任务；用 Lua 把"取 + 删"做成原子操作（`ZPOPMIN` 只按最小 score 弹出，不判断是否到期，要配合到期检查）。
5. **限流 zset 的 member 只用时间戳**：同一毫秒的请求互相覆盖，计数偏小；member 要带唯一后缀（UUID/请求 ID）。
6. **线上执行 `KEYS *`**：O(n) 遍历并阻塞整个实例；用 `SCAN` 循环。
7. **把 hash 的 512/64、zset 的 128/64 当成固定常数**：它们是默认配置，能改；7.0 起配置名从 `*-ziplist-*` 改成 `*-listpack-*`。
8. **以为 `embstr` 的 SDS 头是 18 字节**：那是 `sdshdr64` 的布局；`embstr` 用 `sdshdr8`，头 3 字节，`16 + 3 + 44 + 1 = 64`。
9. **以为 list 是"双向循环链表"或"能当堆"**：实际是 quicklist（双向链表 + listpack），能当栈/队列/双端队列，不能当堆。
10. **以为"过期就立刻删"**：惰性删除 + 定期抽样删除，过期 key 可能还占着内存；从节点也不主动删，等主节点同步 `DEL`。
11. **以为所有时间参数都是秒**：`PEXPIRE`/`PTTL`/`PX` 是毫秒，`EXPIRE`/`TTL`/`EX` 是秒。
12. **以为单线程 = 并发安全**：单条命令原子，多条组合仍要 Lua/事务；`INCR` 不是幂等的，超时重试会多加。
13. **`redis-cli -a 密码`**：密码会出现在 `ps` 和 history 里；用 `REDISCLI_AUTH` 环境变量或 `--askpass`。
14. **大 key 用 `HGETALL` / `LRANGE 0 -1` / `DEL`**：O(n) 阻塞；用 `HSCAN`、限制范围、`UNLINK`。

### 9.4 工业界对照：同样的问题，别人怎么做

| 问题 | Redis 方案 | 其他常见方案 | 怎么选 |
|---|---|---|---|
| 分布式锁 | `SET NX PX` + Lua 校验删除；Redisson 看门狗/可重入 | etcd lease + revision；ZooKeeper 临时顺序节点 | 追求性能、可接受极小概率 → Redis；要求强一致 → etcd/ZooKeeper |
| 延迟队列 | zset（score=时间戳）+ Lua 原子取 | RabbitMQ TTL + 死信队列；Kafka + 时间轮 | 量小、不想引入 MQ → Redis；要求不丢、可重试 → 专业 MQ |
| 滑动窗口限流 | zset + Lua | 网关本地令牌桶/漏桶（Nginx `limit_req`、Envoy）；Spring Cloud Gateway 限流 | 分布式精确限流 → Redis；单机高吞吐 → 本地令牌桶 + Redis 配额度 |
| 排行榜 | zset（`ZINCRBY` / `ZREVRANGE`） | 数据库 `ORDER BY` + 索引；ES 排序 | 实时更新、高频读写 → Redis 几乎是最省事的方案 |
| 签到 / 在线状态 | bitmap（`SETBIT` / `BITCOUNT`） | set/hash 存 ID；数据库行 | 状态只有 0/1 且下标连续 → bitmap；需要附加信息 → hash |

> 所以，Redis 不是"银弹"，它的定位很清楚：**用内存换延迟，用单线程换简单，用编码换空间**；一旦要求强一致、复杂查询、可靠消息，就该考虑 etcd、数据库、Kafka 这些专门的系统。

---

## 十、小结

回到开头那条 `SET teacher mark`。现在可以把它拆成三层来看：

1. **协议层**：客户端通过 TCP 发来 RESP 命令，单线程事件循环逐条执行，所以单条命令天然原子；
2. **结构层**：key 在全局 dict 里用 `hash & (size-1)` 定位，value 根据数据规模在 `int`/`embstr`/`raw`、`listpack`/`hashtable`、`intset`/`hashtable`、`listpack`/`skiplist`、`quicklist` 之间自动换挡；
3. **语义层**：`INCR` 把读改写压成一条命令，`SET NX PX` + Lua 把锁做对，`SETBIT` 把签到压成位数组，zset 用 score 同时撑起排行榜、延迟队列和限流。

真正值得带走的，是三个判断：

- **选类型就是选访问模式**：按 key 读写用 string/hash，两头进出用 list，去重和集合运算用 set，按分数排序用 zset。
- **编码是空间与速度的自动权衡**：小数据用连续内存省空间，大数据换哈希表/跳表换速度；`OBJECT ENCODING` 可以随时验证。
- **单条命令原子，不等于多条命令原子**：凡是"先读再改"的组合（解锁、取任务、限流），都要用 Lua 收进一个原子单元。

最后记住几个数字和命令：`44`（embstr 边界）、`512/64`（hash 阈值）、`512`（intset 阈值）、`128/64`（zset 阈值）、`SET key val NX PX`（加锁）、`Lua 比对再 DEL`（解锁）、`ZADD + ZREVRANGE`（排行榜）。下次再看到 `SET teacher mark`，你会知道它背后站着 SDS、dict、单线程事件循环，以及一套按规模自动换挡的编码策略。
