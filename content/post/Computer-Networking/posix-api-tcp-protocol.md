+++
date = '2026-12-16T17:00:00+08:00'
draft = false
title = 'POSIX API 与 TCP 协议栈：从 socket 到 11 个状态'
summary = 'connect/listen/accept 背后，内核协议栈到底做了什么？listen 建出的半连接队列与全连接队列、backlog 的三次演变、SYN 泛洪与 SYN Cookie、close 触发的四次挥手、11 个状态的四条路径、大量 CLOSE_WAIT 与 TIME_WAIT 的成因和解法、keepalive 与应用层心跳、滑动窗口与拥塞窗口——把 POSIX API 和内核里的 TCP 状态机对上号'
weight = 13
+++

## POSIX API 与 fd/TCB：一次系统调用改了什么

POSIX API 是 Unix/Linux 系统调用的统一接口标准：`socket`、`bind`、`listen`、`accept`、`recv`、`send`、`close` 这些函数在不同发行版（Ubuntu、CentOS、RedHat）和不同 Unix 系统上保持一致的参数与行为，代码才能跨平台编译运行。

| 角色 | 调用顺序 | 说明 |
| --- | --- | --- |
| 服务端 | `socket` → `bind` → `listen` → `accept` → `recv`/`send` → `close` | `bind` 绑定 IP/端口，`listen` 开启监听，`accept` 取出已完成握手的连接 |
| 客户端 | `socket` →（可选 `bind`）→ `connect` → `send`/`recv` → `close` | 客户端一般不 `bind`，由内核自动选源端口；`fcntl` 用来设阻塞/非阻塞 |
| 辅助 | `epoll_create` / `epoll_ctl` / `epoll_wait` | IO 多路复用，不属于 TCP 协议栈本身 |

一个 socket 在内核里由两部分组成：

- **文件描述符 fd**：进程 fd 表里的一个下标，内核用位图/基数树找最小空闲位分配。它只是“句柄”，本身不存连接状态。
- **TCP 控制块（TCB）**：`struct sock` / `struct tcp_sock`，里面是五元组、收发缓冲区、序号、窗口、定时器和状态机。

几个调用的真实语义：

- `socket()` 只创建 fd 和空的 TCB 骨架，不分配完整的收发缓冲区；
- `bind()` 把本地 IP、端口写进 TCB；
- `listen()` 把 TCB 状态置为 `TCP_STATUS_LISTEN`，并分配**半连接队列**和**全连接队列**；
- `accept()` 从全连接队列取出一个已经完成三次握手的连接，**新分配一个 fd** 并绑定到它的 TCB；
- **半连接阶段还没有 fd**：客户端只发了 SYN、还没完成握手时，内核用轻量的 `request_sock` 表示它，不占进程 fd。这也是为什么“SYN 泛洪”能打满半连接队列却不会消耗服务端的 fd。

![一条 TCP 连接的一生](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170011195.png)

## connect、listen、accept 与三次握手

### 三次握手：交换初始序号

| 步骤 | 方向 | 报文 | 关键字段 | 状态变化 |
| --- | --- | --- | --- | --- |
| ① | 客户端 → 服务端 | SYN | `seq = x`（随机初始序号 ISN） | 客户端 `CLOSED → SYN_SENT` |
| ② | 服务端 → 客户端 | SYN + ACK | `seq = y`，`ack = x + 1` | 服务端 `LISTEN → SYN_RCVD` |
| ③ | 客户端 → 服务端 | ACK | `ack = y + 1` | 双方进入 `ESTABLISHED` |

两个容易忽略的点：

- **SYN 消耗一个序号**：所以确认号是 `x + 1` 而不是 `x`；同理，后面的 FIN 也消耗一个序号。
- **初始序号是随机的**（32 位），避免被猜到序号后伪造报文（盲注入）；三次握手同时确认了“双方的收发通道都通”，并约定了双向的起始序号。

### connect、listen、accept 各自做什么

- **`connect()`** 是主动打开：发送 SYN，阻塞等待 SYN+ACK（所以阻塞式 `connect` 会卡到握手完成或超时）。对端没有监听时，内核回 RST，`connect` 返回 `ECONNREFUSED`。
- **`listen()`** 是被动打开：把 TCB 置为 `LISTEN`，之后内核协议栈自动回应 SYN+ACK、等待 ACK，**握手全程在软中断/协议栈里完成，不需要应用参与**。应用不调 `listen`，端口就没有在监听，SYN 会直接被拒绝。
- **`accept()`** 不参与握手，它只是从**全连接队列**里取走一个已经 `ESTABLISHED` 的连接并分配新 fd。队列为空时阻塞（非阻塞 fd 返回 `EAGAIN`）。

所以 `accept` 的回调里要把新连接取干净。ET 模式下尤其如此：监听 fd 注册了 `EPOLLET`，一次事件只提醒一次，如果只 `accept` 一个就回去等，剩下的连接会一直躺在队列里：

```c
/* ET 下的 accept：循环取到 EAGAIN，且监听 fd 必须是非阻塞的 */
for (;;) {
    int cfd = accept4(lfd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
    if (cfd < 0) {
        if (errno == EINTR) continue;
        if (errno == EAGAIN || errno == EWOULDBLOCK) break;
        /* EMFILE / 其他错误 */
        break;
    }
    /* 为新连接建 conn_item、注册 EPOLLIN | EPOLLET ... */
}
```

### 延伸：同时打开与 TCP P2P

三次握手不只“客户端 connect、服务端 listen”这一种形态。如果**双方同时调用 `connect`**，没有 `LISTEN` 状态，会走“同时打开”路径：

```text
双方 CLOSED → SYN_SENT（各自发 SYN）
收到对端 SYN（还没收到 ACK）→ SYN_RCVD，回 SYN+ACK
收到对端 SYN+ACK → ESTABLISHED
```

TCP P2P 就利用这一点：两端代码完全对称，各自 `bind` 本地端口（比如都绑 8000），再 `connect` 对方的 8000，不需要 `listen`。在 Linux 回环上可以这样复现：两个线程分别 `bind` 18000 和 18001，用 `pthread_barrier_wait` 对齐后同时 `connect` 对方，两次 `connect` 都返回 0；如果一端先 `connect` 而另一端还没 `bind`，就会收到 `ECONNREFUSED`——**“同时”是关键**。真实 P2P（迅雷、IoT 直连）更常用 UDP 打洞 + STUN，因为 TCP 同时打开对 NAT 和时序要求太苛刻，但 TCP 状态机本身是支持它的。

## listen 参数与 backlog：半连接队列和全连接队列

`listen(fd, backlog)` 看起来只是“开始监听并设个队列长度”，实际上它背后有两个队列：

| 队列 | 存什么 | 状态 | 是否占 fd | 受什么限制 |
| --- | --- | --- | --- | --- |
| 半连接队列 `syn_queue` | 收到 SYN、回了 SYN+ACK、还没收到第三次 ACK 的连接 | `SYN_RCVD` | 否（`request_sock`） | `net.ipv4.tcp_max_syn_backlog`（实测 512），SYN Cookie 可兜底 |
| 全连接队列 `accept_queue` | 已完成三次握手、等应用 `accept()` 的连接 | `ESTABLISHED` | 否（还没 `accept` 就没有 fd） | `listen` 的 `backlog`，且被 `net.core.somaxconn` 截断（实测 4096） |

第三次握手的 ACK 到达时，内核按四元组在 `syn_queue` 里找到对应节点，把它**移动**（不是复制）到 `accept_queue`。

![listen 之后的两个队列](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170014772.png)

### backlog 的三次历史演变

课程里提到 backlog 的含义随内核版本改过三次，这个脉络能解释很多“为什么书上说的和实际不一样”：

1. **早期**：`backlog` 只限制半连接队列 `syn_queue`。缺点是应用 accept 慢时，全连接队列可能无限堆积。
2. **中间版本**：限制“未分配 fd 的 TCB 总数”，即 `syn_queue + accept_queue` 的总和。好处是应用长时间不 `accept` 时资源不会失控。
3. **现代 Linux**：`backlog` 只限制 `accept_queue` 的长度（`sk_max_ack_backlog`），同时不能超过 `net.core.somaxconn`；`syn_queue` 单独由 `tcp_max_syn_backlog` 控制。

### 怎么观察两个队列

`ss -lnt` 的两列正好对应全连接队列：

```text
$ ss -lnt
State   Recv-Q  Send-Q  Local Address:Port
LISTEN  0       4096    0.0.0.0:2048
```

- **`Send-Q`**：`backlog` 上限（被 `somaxconn` 截断后的值）；
- **`Recv-Q`**：当前全连接队列里排着、还没被 `accept()` 取走的连接数。

当 `Recv-Q` 长时间接近 `Send-Q`，说明应用 `accept` 不够快，或者根本卡住了。溢出次数可以看：

```bash
nstat -az TcpExtListenOverflows TcpExtListenDrops
```

### 队列满了会怎样

- **`syn_queue` 满**：新到的 SYN 被丢弃（或走 SYN Cookie），客户端收不到 SYN+ACK，按 1s、3s、7s… 重传。上一篇实测单端口 3.5 万连接时，`TcpExtTCPSynRetrans = 66953`，每 1000 个连接耗时从 30ms 涨到 4 秒，就是 SYN 队列溢出导致的。
- **`accept_queue` 满**：第三次握手的 ACK 默认被丢弃（`tcp_abort_on_overflow = 0`），客户端以为自己连上了，服务端却没收到；客户端重传 ACK 或数据后可能被救回来，也可能超时。把 `tcp_abort_on_overflow` 设为 1 则直接回 RST，客户端看到 `ECONNREFUSED`——两种行为都不是“正常”，根本办法是让 `accept` 跟上或调大队列。

## SYN 泛洪的解决方案

**攻击原理**：攻击者伪造大量源 IP，只发 SYN、不回第三次 ACK。每个 SYN 都会让服务端分配一个 `request_sock`、进入 `SYN_RCVD` 并挂上重传定时器，直到超时才释放。半连接队列（默认 512）被占满后，正常用户的 SYN 也被丢掉，服务不可用。因为源 IP 是伪造的，SYN+ACK 发给了不存在的地址，攻击成本很低。

### 传统防御

1. **SYN Cookie**（`net.ipv4.tcp_syncookies = 1`，本机默认已开）
   - 思路：队列满时不保存半连接状态，而是把 `seq` 编码成 `hash(源IP, 目的IP, 源端口, 目的端口, 时间)` 加一个计数器，作为 SYN+ACK 的初始序号发回去；
   - 客户端第三次握手的 ACK 里 `ack - 1` 就是那个 hash，服务端重新算一遍，对得上才分配 TCB、建立连接；
   - 代价：SYN+ACK 里没法带完整的 TCP 选项（窗口缩放、SACK 等），连接建立后性能会打折扣，所以只在队列满时启用。
2. **调大队列、缩短重传**：增大 `net.ipv4.tcp_max_syn_backlog`；减小 `net.ipv4.tcp_synack_retries`（默认 5，改成 1~2 能让半连接更快超时释放）。
3. **应用及时 `accept`**：减少连接在队列里的停留时间（但这防不了伪造源 IP 的攻击，因为攻击连接永远完不成握手）。

### 现代防御

云主机和机房通常在服务端前面就拦掉了：云 WAF / DDoS 清洗中心、硬件防火墙、四层负载均衡（SYN 代理：负载均衡器先替后端完成握手）、入口限速。课程里说“backlog 限制 SYN 队列能一定程度防 DDoS，但现代防火墙/堡垒机已前置防护”，就是这个意思。

要区分两个概念：**SYN 泛洪打的是半连接队列**（握手完不成），**`accept` 队列满**是应用取连接太慢（握手已完成），两者现象都是“连不上”，但排查方向完全不同。

## close 与四次挥手

`close()` 严格来说不是网络函数，而是文件系统调用：关闭 fd、把引用计数减一；当最后一个引用也没了，才触发 TCP 的关闭流程——**发一个 FIN 报文**（可以理解成“带 FIN 标志的特殊 send”），然后等待对端确认。如果同一个 socket 被 `dup` 成多个 fd，只 `close` 其中一个不会发 FIN。

### 四次挥手

| 步骤 | 方向 | 报文 | 含义 |
| --- | --- | --- | --- |
| ① | 主动方 → 被动方 | FIN（`seq = u`） | “我这边的数据发完了” |
| ② | 被动方 → 主动方 | ACK（`ack = u + 1`） | “知道了”；此时被动方还能继续发数据 |
| ③ | 被动方 → 主动方 | FIN（`seq = v`） | “我这边也发完了” |
| ④ | 主动方 → 被动方 | ACK（`ack = v + 1`） | “收到”；主动方进入 `TIME_WAIT` |

**为什么是四次而不是三次？** TCP 是全双工的，两个方向各自独立关闭。被动方收到 FIN 时，自己的发送缓冲区里可能还有数据没发完，所以先回 ACK 表示“收到你的关闭请求”，等数据发完再发自己的 FIN。如果被动方正好也没数据要发，ACK 和 FIN 会被延迟确认合并成一个报文，抓包时看起来就是三次——这是合法的。

几个和代码相关的细节：

- **`recv()` 返回 0 表示收到 FIN**，对端关闭了写方向。应用应该停止读并 `close`；如果对端是“发完数据就半关闭、还要读响应”，服务端在 `recv` 返回 0 后要把剩余响应写完再 `close`。
- **`send()` 到已关闭的连接**会触发 `SIGPIPE`（默认杀进程），网络库通常 `signal(SIGPIPE, SIG_IGN)` 并用 `MSG_NOSIGNAL`，让 `send` 返回 `EPIPE`。
- **`shutdown()` 与 `close()`**：`shutdown(fd, SHUT_WR)` 只关闭写方向（半关闭），还能继续读，而且不释放 fd；`close()` 才是全关并释放 fd。课程说“强烈不建议用 shutdown”，这个说法太绝对：只需要“发完请求但仍要读响应”的场景（比如管道式客户端）确实要用 `shutdown(SHUT_WR)`；普通服务器直接 `close` 即可，别用 `shutdown` 代替 `close`（fd 会泄漏）。
- **FIN 和数据的顺序**：`send` 和 `close` 连着调用时，若发送缓冲区没被刷走，FIN 可能和数据合并成一个包；协议栈仍会拆成“数据到达”和“FIN 到达”两个事件，`recv` 先返回数据，下一次返回 0。

## TCP 时序转移与 11 个状态

TCP 的状态机一共 11 个状态。把它们按“建立 / 主动关闭 / 被动关闭”三条路径记，比死背状态图容易得多：

![TCP 的 11 个状态与四条路径](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170018130.png)

| 状态 | 含义 | 谁进入 | 怎么离开 |
| --- | --- | --- | --- |
| `CLOSED` | 初始/结束状态 | 初始、关闭完成 | `listen` → `LISTEN`；`connect` → `SYN_SENT` |
| `LISTEN` | 服务端监听 | 服务端 `listen()` | 收到 SYN → `SYN_RCVD` |
| `SYN_SENT` | 已发 SYN，等 SYN+ACK | 客户端 `connect()` | 收到 SYN+ACK → `ESTABLISHED`；收到 SYN → `SYN_RCVD`（同时打开） |
| `SYN_RCVD` | 已回 SYN+ACK，等 ACK | 服务端收到 SYN；同时打开 | 收到 ACK → `ESTABLISHED` |
| `ESTABLISHED` | 连接已建立，可收发数据 | 握手完成 | `close()` → `FIN_WAIT_1`；收到 FIN → `CLOSE_WAIT` |
| `FIN_WAIT_1` | 主动关闭：已发 FIN | 主动方 `close()` | 收到 ACK → `FIN_WAIT_2`；收到 FIN → `CLOSING` |
| `FIN_WAIT_2` | 主动关闭：收到 ACK，等对端 FIN | 主动方 | 收到 FIN → `TIME_WAIT` |
| `CLOSING` | 双方同时关闭 | 在 `FIN_WAIT_1` 先收到对端 FIN | 收到 ACK → `TIME_WAIT` |
| `TIME_WAIT` | 主动关闭：等 2MSL | 主动方 | 2MSL 超时 → `CLOSED` |
| `CLOSE_WAIT` | 被动关闭：收到 FIN 并回了 ACK | 被动方 | 应用 `close()` → `LAST_ACK` |
| `LAST_ACK` | 被动关闭：已发 FIN，等最后 ACK | 被动方 | 收到 ACK → `CLOSED` |

四条路径：

- **主动关闭**：`ESTABLISHED → FIN_WAIT_1 → FIN_WAIT_2 → TIME_WAIT → CLOSED`
- **被动关闭**：`ESTABLISHED → CLOSE_WAIT → LAST_ACK → CLOSED`
- **同时关闭**：`FIN_WAIT_1 → CLOSING → TIME_WAIT`（发出 FIN 后先收到对端的 FIN，而不是对端对自己 FIN 的 ACK）
- **同时打开**：`SYN_SENT → SYN_RCVD → ESTABLISHED`

几个容易记错的地方：

- **`CLOSING` 不是“ACK 丢了”**。ACK 丢了只会触发重传；`CLOSING` 是双方几乎同时 `close()`、FIN 交叉到达时才会进入的中间状态。
- **`TIME_WAIT` 只出现在主动关闭方**；被动关闭方走 `CLOSE_WAIT → LAST_ACK → CLOSED`，不会经过 `TIME_WAIT`。
- **没有 `TIME_WAIT_2` 这个状态**，那个位置是 `FIN_WAIT_2`。课程笔记里说“TIME_WAIT 2”其实是把 `FIN_WAIT_2` 念串了。
- **`TIME_WAIT` 持续 2MSL**（Maximum Segment Lifetime），Linux 里固定为 **60 秒**（`TCP_TIMEWAIT_LEN`），不是可调参数。两个作用：① 最后那个 ACK 如果丢了，对端会重传 FIN，主动方还在 `TIME_WAIT` 里就能重发 ACK，保证被动方正常关闭；② 让旧连接在网络里滞留的报文过期，避免相同四元组的新连接收到旧数据。
- **`FIN_WAIT_2` 可能一直停留**：如果被动方收到 FIN 后一直不 `close`，主动方会停在 `FIN_WAIT_2`。只有主动方已经 `close` 了 fd（孤儿 socket）时，`tcp_fin_timeout`（默认 60s）才会把它收走；应用还拿着 fd 不放，它就一直在。

观察状态用 `ss` 最方便：

```bash
ss -tan                          # 所有 TCP 连接及状态
ss -tan state time-wait          # 只看 TIME_WAIT
ss -tanp state close-wait        # 看 CLOSE_WAIT 属于哪个进程
ss -s                            # 各状态数量汇总
```

## 大量 CLOSE_WAIT 与 TIME_WAIT 的原因与解决方案

这两个状态经常一起出现在面试和线上故障里，但性质完全相反：**`CLOSE_WAIT` 堆积是代码 bug，`TIME_WAIT` 多通常是连接模型的成本。**

![CLOSE_WAIT 与 TIME_WAIT 对照](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170021765.png)

### CLOSE_WAIT：应用收到 FIN 却忘了 `close`

**含义**：被动关闭方收到对端 FIN，内核回了 ACK 并进入 `CLOSE_WAIT`，接下来等应用调用 `close()` 发自己的 FIN。应用不调，它就永远停在这。

**大量出现的典型原因**：

- 代码分支漏掉 `close`：错误处理、异常 `return`、`continue` 路径上忘了关 fd；
- 业务线程卡住：读/写阻塞、等锁、等下游响应，拿着连接不释放；
- 连接池/线程池借出后没有归还或上限失控；
- 对端半关闭而本端还在傻等更多数据（把 `recv == 0` 当成“暂时没数据”）。

**排查**：

```bash
ss -tanp state close-wait        # 看 pid/进程名，定位是哪段代码
ls /proc/<pid>/fd | wc -l        # 对照进程 fd 总数，确认是否泄漏
```

**解决**：修代码，保证每条路径都会 `close`（C 里用统一的收尾标签，C++ 用 RAII）；给连接加空闲超时（`SO_RCVTIMEO` 或 Reactor 里的定时器）；连接池设上限并检查归还逻辑。`CLOSE_WAIT` 不会自己消失，也不能靠改内核参数解决。

### TIME_WAIT：主动关闭方的正常收尾

**含义**：主动关闭方发完最后一个 ACK 后进入 `TIME_WAIT`，等 2MSL（Linux 60 秒）再彻底释放。

**大量出现的典型原因**：

- 短连接高并发：HTTP 短连接、RPC 每次新建连接，服务端或代理主动关闭；
- 服务端先 `close`：很多 HTTP 服务器/反向代理在响应后主动关连接，TIME_WAIT 全留在自己这边；
- 压测工具频繁建连断连。

**后果**：`TIME_WAIT` 连接仍占着四元组（源 IP、源端口、目的 IP、目的端口）。客户端或代理的本地端口被占满后，新连接 `connect` 报 `EADDRNOTAVAIL`（`Cannot assign requested address`）；服务端监听端口固定，但四元组还取决于对端 IP/端口，海量短连接时同样会堆积内存和端口。

**解决方案**（按推荐顺序）：

1. **改成长连接 / 连接池**：最根本。HTTP 用 `Connection: keep-alive`，RPC 用长连接复用，从源头减少关闭次数。
2. **让客户端先关**：谁的 `TIME_WAIT` 谁承担，客户端端口多、影响小；服务端配置成响应后不主动关（等客户端关或超时）。
3. **`net.ipv4.tcp_tw_reuse = 1`**：允许把 `TIME_WAIT` 状态的连接四元组复用于**新的出向连接**（客户端/代理连后端），需要 `tcp_timestamps = 1`。注意它默认是 2（仅回环），且**对服务端监听 socket 被动关闭产生的 TIME_WAIT 无效**。
4. **`net.ipv4.tcp_max_tw_buckets`**：限制 `TIME_WAIT` 总数（默认 32768），超出的直接 RST 掉——是缓解，不是根治，日志里会出现 `TCP: time wait bucket table overflow`。
5. **`SO_REUSEADDR`**：只是允许服务重启时绑定处于 `TIME_WAIT` 的端口，不减少 `TIME_WAIT`。
6. **`SO_LINGER {1, 0}`**：`close` 时直接发 RST 跳过四次挥手，适合压测清理；生产里用可能丢数据、对端看到 `ECONNRESET`，慎用。
7. **`net.ipv4.tcp_tw_recycle`**：在 Linux 4.12 已被移除，NAT 环境下会误伤正常连接，**不要再用**。

| 对比 | CLOSE_WAIT | TIME_WAIT |
| --- | --- | --- |
| 谁进入 | 被动关闭方（收到 FIN 的一方） | 主动关闭方（先 `close` 的一方） |
| 触发条件 | 收到 FIN 回 ACK 后，应用还没 `close` | 主动 `close` 并完成四次挥手 |
| 是否正常 | 短暂出现正常，大量堆积 = bug | 正常收尾状态，等 2MSL（60s） |
| 典型原因 | 漏 `close`、fd 泄漏、线程卡住 | 短连接、服务端先关、压测 |
| 排查 | `ss -tanp state close-wait` | `ss -tan state time-wait`、`ss -s` |
| 解决 | 修代码 + 空闲超时 | 长连接 / 客户端先关 / `tcp_tw_reuse` |

## TCP keepalive 与应用层心跳包

长连接最怕“半开连接”：对端机器断电、进程被杀、NAT 表项过期，但本端 socket 还停在 `ESTABLISHED`，以为连接还活着，继续往里写数据。保活就是解决这个问题的。

### TCP keepalive：内核代发的探测

- **默认关闭**，需要 `setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &on, sizeof(on))` 打开；
- 打开后按内核参数工作：**空闲 7200 秒**后开始探测，每隔 **75 秒**发一个探测包，连续 **9 次**没收到响应才判定连接断开——总耗时约 **2 小时 11 分**：

```text
$ sysctl net.ipv4.tcp_keepalive_time net.ipv4.tcp_keepalive_intvl net.ipv4.tcp_keepalive_probes
net.ipv4.tcp_keepalive_time = 7200
net.ipv4.tcp_keepalive_intvl = 75
net.ipv4.tcp_keepalive_probes = 9
```

- 可以按连接用 `TCP_KEEPIDLE`（空闲多久开始）、`TCP_KEEPINTVL`（间隔）、`TCP_KEEPCNT`（次数）覆盖全局值：

```c
int on = 1, idle = 60, intvl = 10, cnt = 3;
setsockopt(fd, SOL_SOCKET,  SO_KEEPALIVE, &on,    sizeof(on));
setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE,  &idle,  sizeof(idle));
setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof(intvl));
setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT,   &cnt,   sizeof(cnt));
```

**keepalive 能做什么**：对端主机掉电、断网、NAT 映射消失时，探测包收不到 ACK，内核最终把连接标成超时并通知应用（`ETIMEDOUT` / `EPOLLERR`）。

**不能做什么**：

- 对端主机活着、但**应用进程卡死/死锁/线程池打满**，内核协议栈仍会自动回 ACK，keepalive 认为连接健康——它检测的是“主机和网络在不在”，不是“业务在不在”；
- 中间有七层代理或某些 NAT 会代替对端回 ACK，探测也失效；
- 默认 2 小时太长，NAT 表项通常 300 秒就超时了，等不到 keepalive 出手。

### 应用层心跳：业务自己的 PING/PONG

应用层心跳是双方约定在应用协议里的保活报文：WebSocket 的 ping/pong 帧、MQTT 的 `PINGREQ/PINGRESP`、Redis 主从的 `REPLCONF ACK`、自研协议里的心跳包。接收方必须回一个 PONG，发送方连续几次收不到就判定掉线、关闭连接并触发重连。

![keepalive 与应用层心跳](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170029171.png)

它比 keepalive 多出来的价值：

- **能发现应用层卡死**：进程卡住就回不了 PONG；
- **能测 RTT**：心跳往返时间直接反映链路质量；
- **能携带状态**：比如同步水位、负载、业务状态；
- **能触发业务动作**：摘除节点、切换主从、重连。

代价是常驻流量和处理开销：100 万连接 × 每 30 秒一次心跳 ≈ 每秒 3.3 万个心跳包，心跳处理必须轻量，并且要**错峰发送**（按连接 id 打散），否则整点会出现“心跳风暴”。

**怎么选**：生产里通常两层都要——TCP keepalive 做兜底（比如 `idle=60s, intvl=10s, cnt=3`，约 90 秒发现主机级故障），应用层心跳做业务级检测（间隔必须小于 NAT 表项超时，常见 300 秒，一般取 30~60 秒）。只开 keepalive 不放心跳，是长连接服务最常见的线上坑之一。

## 拥塞窗口与滑动窗口的初步了解

### `send` / `recv` 只是拷贝

`send(fd, buf, n, 0)` 返回成功，只表示数据从用户空间拷进了内核的发送缓冲区（`wmem`），**不代表已经发到网络上**。什么时候发、发多大、怎么分段，由协议栈决定：连续 `send(100)`、`send(200)`、`send(400)` 可能被合并成一个 700 字节的段发出去；加 `sleep` 又可能分成几个段。`recv` 同理，只是从内核接收缓冲区（`rmem`）往用户空间拷，一次 `recv(1000)` 和十次 `recv(100)` 拿到的是同一个字节流，边界由发送方的 `send` 决定而不是接收方的 `recv` 决定。

MTU 是链路层一次能传的最大单元（以太网默认 1500 字节）。IPv4 头 20 字节 + TCP 头 20 字节（带时间戳选项再加 12 字节），所以 TCP 一次能带的数据 MSS 约 **1460 字节**（常见 1448）。超过 MTU 由 IP 层分片、接收端重组；TCP 自己也会按 MSS 分段。课程笔记里说“TCP/UDP 头约 200 字节、负载约 1300 字节”是把以太网头和各种选项都算进去了，实际 IPv4/TCP 无选项时 MSS 是 1460。

### 序号、确认号与延迟确认

- **`seq`（Sequence Number）**：本端发送字节流的编号，每个新数据段的 `seq` 按前面发了多少字节递增（课程笔记里的“screen number”是听写错误，应为 sequence number）。
- **`ack`（Acknowledgment Number）**：本端期望收到的下一个字节序号，采用**累积确认**：确认了 100，就表示 100 之前的都收到了。`ack` 停滞往往意味着丢包或对端没在收。
- **延迟确认**：接收方收到数据后不立刻回 ACK，而是等一小会儿，看能不能搭上反向数据或合并多个 ACK。Linux 不是固定 200ms：最小 40ms（`TCP_DELACK_MIN = HZ/25`）、上限 200ms（`TCP_DELACK_MAX = HZ/5`），随连接自适应。它和 Nagle 算法凑在一起，可能让“发一个小包再等 ACK”的场景平白多出 40ms 延迟。

### 滑动窗口（rwnd）：流量控制

接收方在每个 ACK 里用 **Window Size** 字段通告“我的接收缓冲区还能收多少字节”，发送方据此限制未确认数据量——这就是**流量控制**，防止发得太快把接收方缓冲区冲垮。

- 窗口内（未确认）的字节可以连续发送，不必每发一个都等 ACK；
- 收到 ACK 后窗口左边界右移，接收方缓冲区腾出空间后窗口右边界右移，所以叫“滑动窗口”；
- 传统 Window Size 字段只有 16 位，最大 65535 字节；现代内核通过 **窗口缩放选项**（Window Scale，RFC 7323）把窗口扩大到 1GB 量级。抓包看到 `Win=29200`、`Win=65535` 之类不用奇怪，协商了缩放后会按比例放大。

课程笔记里说“TCP 接收缓冲区默认 2048 字节”是不对的：Linux 的 `tcp_rmem` 默认是 `4096 131072 6291456`（min/default/max），初始接收窗口在 64KB 量级；2048 只是某些演示代码里应用层 `rbuf` 的大小。

### 拥塞窗口（cwnd）：拥塞控制

接收方撑不撑得住由 `rwnd` 管，**网络路径堵不堵**则由发送方自己维护的**拥塞窗口 `cwnd`** 管。发送方实际能发多少，取两者较小值：

```text
发送窗口 = min(cwnd, rwnd)
```

拥塞控制分三个阶段：

1. **慢启动**：连接刚建立时不知道网络能扛多少，从小窗口开始试探，每收到一个 ACK 就把 `cwnd` 加 1 个 MSS，效果是**每个 RTT 翻一倍**（指数增长）。注意现代 Linux 的初始窗口是 **10 个 MSS**（IW10，RFC 6928），不是课程笔记里说的从 1 个包开始（1→2→4→8）；10 个 MSS 已经能让大多数短流在一个 RTT 内发完。
2. **拥塞避免**：`cwnd` 涨到慢启动阈值 `ssthresh` 后改成线性增长，每个 RTT 只加 1 个 MSS。
3. **拥塞事件**：
   - 收到 **3 个重复 ACK** → 快重传 + 快恢复：`ssthresh = cwnd / 2`，`cwnd` 减半后线性增长；
   - **超时** → 认为网络严重拥塞：`ssthresh = cwnd / 2`，`cwnd` 直接降回 1 个 MSS，重新慢启动。

课程讲的“慢启动 → 拥塞避免 → 超时减半”是经典的 **TCP Reno** 模型；Linux 现在默认的拥塞控制算法是 **CUBIC**，还有 Google 的 **BBR**，但慢启动、拥塞避免、快重传这些基本框架没有变。想观察自己机器上的窗口：

```bash
ss -ti dst 10.0.0.1        # 看 cwnd、rwnd、rtt、retrans 等
sysctl net.ipv4.tcp_congestion_control   # 当前默认算法
```

![滑动窗口与拥塞窗口](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170025887.png)

一句话区分：**`rwnd` 管“对方吃不吃得下”，`cwnd` 管“路上堵不堵”**，发送窗口是两者中的较小值。

## 小结

把这篇压成一张速查表：

| 主题 | 要记住的结论 |
| --- | --- |
| fd 与 TCB | fd 是进程句柄，TCB 存连接状态；半连接阶段只有 `request_sock`，`accept` 才分配 fd |
| 三次握手 | SYN → SYN+ACK → ACK；SYN/FIN 各消耗一个序号；握手由内核完成，`accept` 只是取连接 |
| backlog | 现代 Linux 只限 `accept_queue`（且被 `somaxconn` 截断）；`syn_queue` 由 `tcp_max_syn_backlog` 管；`ss -lnt` 的 `Recv-Q/Send-Q` 直接看队列 |
| SYN 泛洪 | 打的是半连接队列；SYN Cookie 不存状态、用 hash 编码 seq；现代靠前置清洗和负载均衡 |
| close 与四次挥手 | close = 释放 fd + 发 FIN；全双工两个方向独立关闭；`recv == 0` 表示对端 FIN |
| 11 个状态 | 主动关闭走 `FIN_WAIT_1 → FIN_WAIT_2 → TIME_WAIT`；被动关闭走 `CLOSE_WAIT → LAST_ACK`；同时关闭才有 `CLOSING` |
| CLOSE_WAIT / TIME_WAIT | 前者堆积是应用漏 `close`（改代码）；后者是主动关闭方等 2MSL（60s，改连接模型） |
| keepalive / 心跳 | keepalive 默认关、默认 2h11m，只测主机不测业务；应用层心跳测业务、防 NAT 超时，间隔要小于 300s |
| 两个窗口 | 发送窗口 = min(cwnd, rwnd)；rwnd 做流量控制，cwnd 做拥塞控制；慢启动初始 10 MSS，每 RTT 翻倍 |
