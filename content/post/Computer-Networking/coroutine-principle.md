+++
date = '2026-12-16T17:30:00+08:00'
draft = false
title = '协程设计原理：从同步异步之争到 ucontext 手写协程库'
summary = '同步代码简单但等网络时干瞪眼，异步回调快但写成回调地狱，协程把两者折中：用同步的写法拿到异步的性能。从 50 个域名请求和千兆网卡两个例子讲清协程要解决什么，再拆开 resume/yield 原语、协程控制块、setjmp/longjmp、ucontext 与汇编三种上下文切换方式，最后用 ucontext 手写一个每协程独立栈、零拷贝的协程库 custom-Coroutine'
weight = 14
+++

## 协程是什么：用户态的轻量级线程

协程（coroutine）是一种**用户态轻量级线程**：它在用户空间里保存自己的栈和寄存器现场，由程序自己决定什么时候让出（yield）、什么时候恢复（resume），内核完全不知道它的存在。它最大的价值是一句话——**用同步的编程方式，写出异步的性能**。

协程不是某种语言特有的东西：C 语言用 `ucontext` 或汇编就能手写（本文的 `custom-Coroutine` 就是），Go 的 goroutine、Python 的 `async/await`、Lua 的 coroutine 只是把这件事做进了语言或运行时。

把它和线程放在一起对比：

| 维度 | 线程 | 协程 |
| --- | --- | --- |
| 调度者 | 内核抢占式调度 | 用户态协作式调度（自己 yield） |
| 切换开销 | 进入内核、切换地址空间/内核栈，微秒级 | 只保存少量寄存器，几十纳秒到微秒级 |
| 栈 | 每线程内核栈 + 用户栈，默认 8MB 量级 | 用户态自己分配，几 KB 到几十 KB |
| 数量级 | 几千个就吃力 | 单进程几万到几十万个 |
| 阻塞影响 | 一个线程阻塞不影响别的线程，但占着栈和调度名额 | 协程里阻塞必须换成让出，否则卡住整个调度器 |
| 同步原语 | 互斥锁、条件变量 | 单线程内无需加锁（多调度器时除外） |

理解协程只需要记住一个类比：**open / setup / close**。就像开冰箱要先开门再关门一样，协程切换也有固定的配套动作——保存当前现场、切换到目标栈、恢复目标现场；离开时再反过来做一遍。把这几步封装成原语，剩下的都是调度策略问题。

## 为什么需要协程：50 个域名与千兆网卡

### 同步串行 vs 异步并发

课程里有一个很直观的实验：解析 50 个域名，每个域名走一次 DNS 查询。

- **同步串行**：查完一个再查下一个，50 次耗时累加，实测约 **0.98s**；
- **异步并发**：一次性发出 50 个请求，用回调或协程等结果，总耗时约等于最慢的那一个，实测约 **0.16s**。

差距来自网络延迟（RTT）而不是 CPU：同步代码在 `recv` 上等结果时，CPU 只能干瞪眼；异步代码把等待时间重叠起来，吞吐自然上去了。

同样的现象也出现在网页渲染上：一个课程详情页要拉三个接口——基本信息、详情、相关列表。串行请求是三者延迟之和，并发请求约等于最慢的那个接口。

![三种并发模型](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216175308971.png)

### 异步回调的代价：回调地狱

异步能跑得更快，但写法会变形。以“先连服务器、收到响应后再发下一个请求”为例，同步代码是直线：

```c
connect(fd, ...);
send(fd, req1, ...);
recv(fd, buf, ...);   // 等
send(fd, req2, ...);  // 继续
recv(fd, buf, ...);
```

改成回调之后，第二段逻辑必须塞进第一段的回调里，第三段再塞进第二段——嵌套越来越深，局部变量要挂到上下文结构体里，错误处理要每层复制一遍，这就是**回调地狱**。Node.js 早期的嵌套回调、C 语言里层层注册的事件回调都是这个形态。

协程的折中是：**代码写成同步的直线，但把“等”这个动作交给调度器**。在 `recv` 里发现数据没到，协程库把当前协程挂起、切到别的协程；epoll 通知数据到了再切回来，从 `recv` 下一行继续执行。对写业务的人来说，代码和同步版一模一样；对 CPU 来说，等待时间被别的协程填满了。

### 千兆网卡的数据接收：7300ms 到 1593ms

笔记里另一个例子是千兆网卡收包：监听 100 个端口，每个端口有客户端连接上来发数据，服务端收完再回写。同步写法用 `epoll_wait` 拿到一批就绪连接后，`for` 循环里逐个 `recv` / `send`；异步写法把每个连接的处理包成一个 job 丢进工作队列，由工作线程（或协程）异步执行。

课程实测同步版耗时 **7300ms**，异步版 **1593ms**，相差约 4.58 倍；笔记里还出现过 730ms 和 0.166s 等数字，那是不同轮次、不同机器上的测量结果，不能和 7300/1593 混着算比例。这个例子的关键不在具体数字，而在代码结构的变化：

```c
// 同步：一批就绪连接串行处理
for (i = 0; i < nready; i++) {
    recv(client[i].fd, ...);
    send(client[i].fd, ...);
}

// 异步：每个连接一个 job，丢进队列并行推进
job->job_function = client_job;
job->user_data = rClient;
workqueue_add_job(&workqueue, job);
```

笔记里这段代码用了 `ntySetNonblock`、`ntySetReUseAddr`、`ntySetAlive` 这些 `nty` 前缀的函数——它们来自课程参考的协程库 **NtyCo**（作者王博靖），和 Java 的 Netty 没有关系；笔记里出现的 “netty code”“native_code_server.c” 都是口误或听写误差。理解了这一点，后面看 `nty_schedule_run`、`nty_poll_inner` 就不会迷路。

## 协程三原语与协程控制块

不管哪个协程库，最核心的原语就三个：

| 原语 | 语义 | 谁来调用 |
| --- | --- | --- |
| `resume(co)` | 恢复某个协程：保存当前现场，切到目标协程的栈和寄存器 | 调度器（或主上下文） |
| `yield()` | 让出 CPU：保存当前协程现场，切回调度器 | 协程自己 |
| `switch(ctx_a, ctx_b)` | 底层上下文切换，前两个原语都靠它实现 | 库内部 |

调度器要做的事则是另外四件：**管理大量协程、决定谁下一个运行（切换策略）、处理 IO 等待、处理定时任务**。为此，每个协程需要一个控制块（TCB 的协程版），至少要放这些东西：

![resume/yield 与协程控制块](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216175313227.png)

我们的 `co_t` 定义在 `src/co_internal.h` 里，核心字段如下：

```c
struct co {
    ucontext_t ctx;        // 寄存器现场：swapcontext 保存/恢复
    void *stack;           // 独立栈，默认 64KB
    size_t stack_size;

    co_func_t func;        // 入口函数
    void *arg;             // 入口参数

    co_status_t status;    // READY / RUNNING / SLEEP / WAIT / EXITED
    co_schedule_t *sched;  // 所属调度器
    int id;

    struct co *rprev, *rnext;  // ready 双向链表指针
    int in_ready;

    uint64_t sleep_until;  // sleep 绝对到期时间（微秒）
    int heap_idx;          // 在 sleep 最小堆中的下标，-1 表示不在堆中

    int wait_fd;           // 正在等待的 fd，-1 表示不在等待
    uint32_t wait_events;
    uint32_t revents;      // epoll 返回的事件掩码，0 表示超时
};
```

注意这里没有把“状态”和“在哪个容器里”混在一起：状态用枚举明确表达，是否在 ready 链表用 `in_ready`，是否在 sleep 堆用 `heap_idx >= 0`，是否在等待用 `wait_fd >= 0`。这样 `co_poll` 带超时这种“同时挂在两个容器里”的情况才不会把状态位搅乱。

## 三种上下文切换方式

### setjmp / longjmp：最朴素的跳转

C 标准库的 `setjmp` / `longjmp` 可以保存和恢复调用环境：

```c
jmp_buf env;
int ret = setjmp(env);
if (ret == 0) {
    // 第一次返回 0：继续正常执行
    do_something();
} else {
    // 从别处 longjmp(env, 1) 跳回来，ret 为传入的非 0 值
}
// 另一个协程里
longjmp(env, 1);
```

用它做协程有三个硬伤：

1. **每个协程要有自己的 `jmp_buf`**，但 `longjmp` 只恢复寄存器，不会自动切栈——必须自己配合栈指针的切换，标准库没提供；
2. **不能跨线程跳转**：`longjmp` 到一个已经退出或属于别的线程的环境是未定义行为；
3. 它的语义是“跳回某个保存点”，对栈帧销毁、局部变量易失性有微妙限制，`-Werror` 下很容易踩坑。

所以 `setjmp/longjmp` 只适合做单线程的轻量跳转，不适合做完整协程库。速度上它比 `ucontext` 快，仅次于汇编。

### ucontext：Linux 自带的上下文切换

glibc 在 `<ucontext.h>` 里提供了完整的用户态上下文 API，这是最容易写对的方案：

| 函数 | 作用 |
| --- | --- |
| `getcontext(&ctx)` | 把当前上下文保存到 `ctx`（初始化用） |
| `makecontext(&ctx, func, argc, ...)` | 给 `ctx` 绑定入口函数和参数，运行在该上下文的栈上 |
| `swapcontext(&old, &new)` | 保存当前上下文到 `old`，并切换到 `new` |
| `setcontext(&ctx)` | 直接切换到 `ctx`（不保存当前） |
| `ctx.uc_link` | 当前上下文函数返回后要切换到的目标上下文 |

课程笔记里的 `ucontext-backup.c` 就是标准玩法：准备 3 个协程上下文 `ctx[0..2]` 和一个主上下文 `main_ctx`，每个协程打印自己的编号后 `swapcontext(&ctx[i], &main_ctx)` 回到主上下文，主上下文按 `count % 3` 轮流 `swapcontext(&main_ctx, &ctx[count % 3])` 恢复它们，输出呈现 `123415263...` 的轮转节奏。核心骨架：

```c
#define _GNU_SOURCE
#include <ucontext.h>

static ucontext_t main_ctx, ctx[3];
static char stacks[3][4096];   // 演示用，真实库至少几十 KB

static void worker(int id) {
    for (;;) {
        printf("%d", id + 1);
        swapcontext(&ctx[id], &main_ctx);   // yield：回主上下文
    }
}

int main(void) {
    for (int i = 0; i < 3; i++) {
        getcontext(&ctx[i]);
        ctx[i].uc_stack.ss_sp = stacks[i];
        ctx[i].uc_stack.ss_size = sizeof(stacks[i]);
        ctx[i].uc_link = &main_ctx;         // 函数返回后回到 main_ctx
        makecontext(&ctx[i], (void (*)(void))worker, 1, i);
    }
    for (int count = 0; count < 30; count++) {
        swapcontext(&main_ctx, &ctx[count % 3]);  // resume
    }
    return 0;
}
```

几个容易忽略的点：

- **栈大小按业务选**：演示里 2048/4096 字节只够打印几个字符；IO 密集型协程调用链浅，可以小一些，做数据处理、递归、大局部数组的协程就要大。NtyCo 默认 128KB，我们默认 64KB，最小 16KB。
- **32 位系统的地址空间**：32 位 Linux 默认用户态 3GB、内核 1GB，几万个协程乘以栈大小很快就撞到 3GB 上限；64 位下虚拟地址空间不再是瓶颈，真正限制变成物理内存（栈页按需触碰）和 VMA 数量。
- **报错别慌**：笔记里编译 `ucontext-backup.c` 出现 `implicit declaration of function`、`undeclared identifier`、`conflicting types`，原因分别是漏了 `#include <ucontext.h>`、漏了 `_GNU_SOURCE`（`ucontext` 在 glibc 里默认不暴露）、以及把 `write()` 的 `const void *` 写成了别的类型；钩子层用到 `dlsym` 还要加 `-ldl`。
- **ucontext 的缺点**：只在类 Unix 系统有；`swapcontext` 内部为了保存/恢复信号掩码会做系统调用，是三种方式里最慢的——这一点后面用实测数据说话。

### 汇编：最快的切换

NtyCo 默认路径用的是 x86-64 汇编 `_switch`，原理不复杂：**保存 A 的寄存器到 A 的 `cpu_ctx`，把 B 的 `cpu_ctx` 加载回寄存器，`ret` 跳到 B 上次停下的位置**。

x86-64 有 16 个通用寄存器，函数调用约定里 `rdi/rsi/rdx/rcx/r8/r9` 传前 6 个参数；上下文结构只关心调用者保存不了的那部分：

```c
// NtyCo 的寄存器现场（x86-64 偏移示意）
struct nty_cpu_ctx {
    void *rsp;   // 0   栈指针
    void *rbp;   // 8   帧指针
    void *rip;   // 16  返回地址 / 下一条指令
    void *rbx;   // 24
    void *r12;   // 32
    void *r13;   // 40
    void *r14;   // 48
    void *r15;   // 56
};
```

新协程初始化时把 `rsp` 指向自己的栈顶、把 `rip` 设为入口函数地址；切换时保存当前 `rsp/rbp/rip` 等，加载目标值，最后一条 `ret` 弹出目标 `rip` 完成跳转。没有系统调用、没有栈拷贝，所以最快；代价是每种 CPU 架构（x86、ARM、PowerPC）都要写一份汇编，还要处理 ABI 对齐细节。

### 三种方式对比

![三种上下文切换方式与栈布局](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216175201218.png)

| 方式 | 实现难度 | 可移植性 | 切换开销（本机实测，ncoro=100） | 适用场景 |
| --- | --- | --- | --- | --- |
| `setjmp/longjmp` | 中（要自己配栈切换） | C 标准，跨平台 | 介于两者之间 | 简单跳转、非协程场景 |
| `ucontext` | 低，API 现成 | Linux/Unix | 约 2.2μs/轮（本库） | 教学、原型、快速实现 |
| 汇编 `_switch` | 高，要懂 ABI | 与架构绑定 | 约 0.35μs/轮（NtyCo 汇编版） | 追求极致性能的生产库 |

> 笔记里说“协程切换性能排名第三”，准确的意思是：在 setjmp/longjmp、ucontext、汇编这三种实现里，**ucontext 最慢**；但它的 API 最友好，所以入门和自研第一版用它完全合理。

## 用 ucontext 写一个协程库：custom-Coroutine

参考 NtyCo 的调度器设计，我们在服务器仓库的 `custom-Coroutine/` 下实现了一个独立的协程库，**刻意不使用汇编，全部基于 ucontext**。先看 NtyCo 的 ucontext 路径是怎么做的，就能明白我们为什么换了一种栈管理方式。

### NtyCo ucontext 路径：共享栈 + 每次拷贝

NtyCo 默认是汇编 + 每协程独立栈；当打开 `_USE_UCONTEXT` 宏时，它为了复用同一套汇编版的内存布局，做了一件很绕的事：

- 所有协程实际运行在调度器的一块**共享执行栈** `sched->stack` 上；
- 每个协程另外在堆上有一块 `co->stack` 作为“栈快照”；
- 协程 yield 时调用 `_save_stack`，把共享栈上从栈顶到当前位置的活跃字节**整段 `memcpy`** 到自己的 `co->stack`；
- 协程 resume 时调用 `_load_stack`，再把 `co->stack` 拷回共享栈，然后 `swapcontext`。

```c
// NtyCo ucontext 路径（简化）
static void _save_stack(nty_coroutine *co) {
    char *top = co->sched->stack + co->sched->stack_size;
    char dummy = 0;
    size_t size = top - &dummy;          // 当前活跃栈帧大小
    if (co->stack_size < size) co->stack = realloc(co->stack, size);
    co->stack_size = size;
    memcpy(co->stack, &dummy, size);     // 整段拷贝
}

static void _load_stack(nty_coroutine *co) {
    memcpy(co->sched->stack + co->sched->stack_size - co->stack_size,
           co->stack, co->stack_size);   // 再拷回去
}
```

这样做能工作，但每次切换都要按“当前用掉的栈深度”做两次内存拷贝，调用链越深越慢，而且共享栈上如果出现越界会互相污染。**ucontext 本身就支持给每个上下文指定独立的 `uc_stack`，根本不需要共享栈。**

### 我们的方案：每协程独立栈 + uc_link 回调度器

`custom-Coroutine` 的结构很直接：

- 每个协程 `malloc` 一块自己的栈（默认 64KB，可配置），配一个独立的 `ucontext_t ctx`；
- 调度器有一个 `ucontext_t main_ctx`，作为所有协程的 `uc_link`；
- `co_yield` 就是 `swapcontext(&co->ctx, &sched->main_ctx)`；调度器恢复协程就是 `swapcontext(&sched->main_ctx, &co->ctx)`；切换时**只保存寄存器现场，不做任何栈拷贝**；
- 协程入口函数返回后，`uc_link` 自动切回 `main_ctx`，调度器看到状态是 `EXITED` 就释放栈和 `co_t`。

创建协程的核心代码（`src/co.c`）：

```c
co_t *co_create_ex(co_func_t func, void *arg, size_t stack_size) {
    co_schedule_t *s = co_schedule_create();      // 每线程一个调度器，不存在则创建
    size_t ss = stack_size == 0 ? CO_DEFAULT_STACK_SIZE : stack_size;
    if (ss < CO_MIN_STACK_SIZE) ss = CO_MIN_STACK_SIZE;
    ss = (ss + 15u) & ~(size_t)15u;               // 16 字节对齐

    co_t *co = calloc(1, sizeof(*co));
    co->stack = malloc(ss);
    co->func = func; co->arg = arg;
    co->sched = s; co->status = CO_STATUS_READY;
    co->wait_fd = -1; co->heap_idx = -1;

    getcontext(&co->ctx);
    co->ctx.uc_stack.ss_sp = co->stack;           // 独立栈
    co->ctx.uc_stack.ss_size = ss;
    co->ctx.uc_link = &s->main_ctx;               // 函数返回后回调度器
    makecontext(&co->ctx, co_trampoline, 0);

    co_ready_push(s, co);
    s->nco++;
    return co;
}
```

这里有两个实践中的细节：

1. **`makecontext` 传参的坑**：它的可变参数类型是 `int`，在 64 位上传指针并不可靠。所以我们不传参数，统一用一个无参跳板 `co_trampoline`，从 `sched->current` 取当前协程：

```c
static void co_trampoline(void) {
    co_schedule_t *s = co_schedule_get();
    co_t *co = s ? s->current : NULL;
    if (!co) return;
    co->func(co->arg);
    co->status = CO_STATUS_EXITED;   // 返回后 uc_link 自动切回 main_ctx
}
```

2. **`getcontext` 会被编译器当成 `setjmp` 类函数**：`-Werror` 下 gcc 会报 `argument 'stack_size' might be clobbered by 'longjmp' or 'vfork'`，因为它认为 `getcontext` 可能二次返回。把 `stack_size` 先规整到一个局部变量 `ss`、`getcontext` 之后只读不改，警告就消失了。

yield 和 resume 的代码短到一眼能看完：

```c
int co_yield(void) {
    co_schedule_t *s = co_schedule_get();
    if (!s || !s->current) return -1;
    co_t *co = s->current;
    co->status = CO_STATUS_READY;
    co_ready_push(s, co);                     // 放回 ready 队尾
    swapcontext(&co->ctx, &s->main_ctx);      // 让出，回到调度器
    return 0;                                 // 再次被恢复时从这里继续
}

int co_resume(co_t *co) {                     // 只允许调度器上下文调用
    co_schedule_t *s = co->sched;
    if (!s || s->current) return -1;
    if (co->in_ready) co_ready_remove(s, co);
    s->current = co;
    co->status = CO_STATUS_RUNNING;
    swapcontext(&s->main_ctx, &co->ctx);
    s->current = NULL;
    if (co->status == CO_STATUS_EXITED) co_destroy(s, co);
    return 0;
}
```

注意 `co_resume` 禁止在协程内部调用（`s->current` 非空就报错），因为 `main_ctx` 是调度器的保存点，在协程里调用会把当前协程的现场覆盖进去。正常使用时业务代码只调 `co_yield` / `co_sleep` / `co_poll` 和钩子化的系统调用，resume 交给调度器主循环。

### 阻塞怎么办：co_poll 与钩子

协程里直接调 `recv` 如果数据没到会阻塞整个线程，所以协程库必须把“等 fd 就绪”变成让出。底层接口是 `co_poll(fd, events, timeout_ms)`：把 fd 注册到调度器的 epoll，记录等待者，切回调度器；epoll 事件到达或超时后调度器把它放回 ready 队列，`co_poll` 返回事件掩码或 0。

上层再通过 `dlsym(RTLD_NEXT, ...)` 拦截 `socket/connect/accept/recv/send/read/write/close`，把“真实非阻塞调用 + EAGAIN 时 `co_poll`”包装成同步 API。这样业务代码里写：

```c
int fd = socket(AF_INET, SOCK_STREAM, 0);
connect(fd, (struct sockaddr *)&addr, sizeof(addr));
send(fd, msg, len, 0);
ssize_t n = recv(fd, buf, sizeof(buf), 0);
close(fd);
```

看起来是阻塞式同步代码，实际上每一步都可能在 `co_poll` 里让出 CPU。钩子层的完整实现、调度器主循环和实测数据放在下一篇讲。

## 笔记纠错与补充

课程笔记信息量很大，但口误、听写误差和前后不一致的地方不少，这里集中列一下，避免照抄踩坑：

| 笔记原文 / 说法 | 问题 | 修正 |
| --- | --- | --- |
| “携程” | 谐音错字 | 应为“协程” |
| “netty code”“native_code_server.c” | 与 Java Netty 无关，听写误差 | 指 NtyCo 的 `nty_` 前缀函数与 `nty_server.c` |
| “porn.c” | 听写错误 | 应为 `coro.c`（协程模块） |
| 50 个域名 0.98s vs 0.16s、0.166s；千兆网卡 7300ms vs 1593ms、730ms；“提升 54%” | 多轮实验数字混用，比例对不上，54% 无出处 | 分成两组实验分别引用；比例按同组数据算（7300/1593≈4.58 倍） |
| “协程切换性能排名第三” | 表述含糊 | 在 setjmp/longjmp、ucontext、汇编三种方式里 ucontext 最慢，但实现最简单 |
| “32 位 1GB 内核空间” | 只说了一半 | 32 位 Linux 默认 3G/1G 划分，用户态 3GB、内核 1GB；64 位下限制变成物理内存与 VMA 数 |
| “状态流转 ready → sleep → wait” | 与代码不符 | 实际是 ready → wait（`co_poll`）或 ready → sleep（`co_sleep`），被唤醒再回 ready；下一篇展开状态机 |
| `ucontext-backup.c` 编译报错 | 漏头文件/宏/库 | 加 `#include <ucontext.h>`、`-D_GNU_SOURCE`，钩子加 `-ldl`；`write` 第二参数是 `const void *` |
| “quark_ine” | 上下文缺失的专有名词 | 无法核实，本文不引用 |
| 协程数量上限“10 万很轻松” | 说法笼统 | 取决于栈大小和物理内存：我们实测 10 万个 64KB 栈协程峰值 RSS 约 500MB，20 万个约 1GB |

## 小结

| 主题 | 结论 |
| --- | --- |
| 协程本质 | 用户态轻量级线程，协作式调度，同步写法异步性能 |
| 核心原语 | `resume` 进入/恢复、`yield` 让出、`switch` 底层切上下文 |
| 控制块 | 栈 + 寄存器现场 + 状态 + 调度器指针 + 各容器挂载字段 |
| 切换方式 | setjmp/longjmp 可移植但难配栈；ucontext 最简单但最慢；汇编最快但绑架构 |
| 栈管理 | NtyCo ucontext 路径用共享栈 + `memcpy` 快照；我们的库每协程独立栈，`swapcontext` 直接切，零拷贝 |
| 关键细节 | `makecontext` 参数是 int，用无参跳板取 `sched->current`；`uc_link` 指向 `main_ctx` 自动回收；`co_resume` 不能在协程内调用 |

下一篇进入调度器内部：ready 链表、sleep 最小堆、wait 表与 epoll 如何协作，带超时的 `co_poll` 为什么同时挂在两个容器里，钩子层怎么处理 `EAGAIN`、`EINPROGRESS` 和 glibc 的 `_FORTIFY_SOURCE` 绕过，以及我们踩到的真实 bug 和实测性能数据。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/custom-Coroutine>
