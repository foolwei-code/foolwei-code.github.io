+++
date = '2026-12-26T21:25:00+08:00'
draft = false
title = '原子操作、CAS 与内存序原理解析'
summary = '面向初学者的 C++ 并发底层指南：用 4 张图讲透 CPU 缓存行与伪共享、MESI 缓存一致性、6 种内存序（relaxed/acquire/release）以及互斥锁与 RocksDB 无锁读跳表实现，附关键代码与实测对比。'
weight = 5
+++

> **一句话建立全局认知**：多线程并发安全靠三根支柱——**原子性**（操作不可分割，靠硬件屏蔽中断 / `LOCK` 锁缓存行）、**可见性**（一个核改了数据，其他核立刻看到，靠 MESI 缓存一致性协议）、**顺序性**（防止编译器和 CPU 乱序重排，靠 C++ `memory_order` 内存序）。

写多线程代码时，很多人只知道「有共享变量就加 `std::mutex`」。但一旦进入高性能组件开发（计数器、自旋锁、无锁队列、并发跳表），你会发现**一把互斥锁的开销可能是原子操作的 6~10 倍甚至更高**。

为了对初学者友好，本文按下面 5 步由浅入深拆解，每一步都配一张直观架构图：
1. **为什么 `++count` 不安全**：从最经典的计数器实验看原子操作与锁的性能差距；
2. **CPU 缓存与伪共享**：为什么寄存器比内存快 300 倍，以及 `alignas(64)` 怎么让程序瞬间提速 5 倍；
3. **硬件怎么保证原子性**：单核屏蔽中断 vs 多核总线嗅探与 **MESI 四状态**；
4. **内存序怎么选**：彻底搞懂 `relaxed` / `acquire` / `release` 与指令重排；
5. **工程落地与关键代码**：自旋锁、CAS、互斥锁四要素，以及 RocksDB 风格的「写加锁、读无锁」跳表。

---

## 一、从 `++count` 说起：什么是原子操作？

在代码里，`++count` 看起来只有一行，但编译成机器指令后其实是 **3 步**：
1. 从内存把 `count` 读进寄存器；
2. 寄存器里加 1；
3. 把新值写回内存。

如果 4 个线程同时执行 `++count`，可能出现「线程 A 刚读出 100，还没写回，线程 B 也读出 100 并写成 101，接着线程 A 又把 101 写回去」——**中间状态暴露，白白丢了一次累加**。

**原子操作**的本质就是「**全做或不做，不可分割**」：其他核心要么看到它执行前的状态，要么看到执行后的状态，绝不可能看到执行到一半的中间态。

### 并发控制方案怎么选？（新手黄金法则）

| 方案 | 核心特点 | 适用场景 |
| --- | --- | --- |
| **互斥锁（`std::mutex`）** | 最基础、最安全，抢不到锁会挂起休眠 | **日常业务首选**，适合复杂临界区、耗时较长的逻辑 |
| **条件变量（`condition_variable`）** | 线程间状态通知（配合互斥锁） | 生产者-消费者队列、等待某个条件成立 |
| **自旋锁（SpinLock）** | 抢不到锁就原地忙等，省去线程切换 | 极短临界区（O(1) 几条指令），且核数充足 |
| **原子变量（`std::atomic<T>`）** | 硬件级原子指令，无需加锁 | **性能敏感的单一变量**（计数器、状态标志、无锁指针） |

> [!IMPORTANT]
> **新手记住这句话**：业务开发**优先用互斥锁 + 条件变量**保证正确；只有在性能压测发现瓶颈，或编写底层高性能组件时，再上原子操作和自定义内存序。

---

## 二、CPU 多级缓存、64B 缓存行与「伪共享」

要理解原子操作在硬件上怎么跑，必须先看清 CPU 的存储金字塔：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261226212156826.png)

从上图抓住 3 个最关键的事实：

1. **速度差 300 倍**：CPU 寄存器访问只要 **0.3 ns**，而主内存要 **100 ns**。为了填平鸿沟，CPU 加了 L1（核心独享，0.9 ns）、L2（核心独享，2.8 ns）、L3（多核共享，12.9 ns）三级缓存；
2. **缓存行（Cache Line）固定 64 字节**：CPU 从内存读数据时，哪怕你只读一个 4 字节的 `int`，它也会顺手把周围 **64 字节整块加载进缓存**（包含 `flag` 状态位、`tag` 地址索引、`data` 数据块）；
3. **写回策略（Write-Back）是把双刃剑**：现代 CPU 修改数据时**不会立刻写回主存**，而是先改自己的缓存并标为“脏数据”，等以后再刷回主存。这大幅提升了速度，却引出了多核之间「我改了缓存，你那边还是旧值」的**缓存一致性问题**。

### 实战陷阱：什么是「伪共享（False Sharing）」？

看图右下角：假设线程 1 疯狂累加变量 `a`，线程 2 疯狂累加变量 `b`，两个变量逻辑上毫无关系。但如果它们在内存里挨在一起、**落进了同一条 64 字节缓存行**，Core 0 每次改 `a` 都会让 Core 1 的整条缓存行失效，反之亦然（缓存乒乓）。

解决办法极其简单：用 C++11 的 `alignas(64)` 把两个热点变量拆到各自独立的 64 字节缓存行里——后面实测直接提速 **5.48 倍**！

---

## 三、硬件怎么保证原子性？单核屏蔽中断 vs 多核 MESI

理解了多核各有独立缓存，原子性的底层实现就水到渠成了：

- **单核处理器**：同一时刻只有一个核心在跑，只要**暂时屏蔽硬件中断**（防止网卡 DMA 中断或时钟中断触发线程切换），就能保证多条指令一气呵成不被打断；
- **多核处理器**：不同核心会同时读写同一块内存，必须靠 **x86 `LOCK` 指令 + 总线嗅探 + MESI 缓存一致性协议**协同解决：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261226212156827.png)

### 两个演进与四个状态，一分钟记住

- **锁粒度的演进**：早期 `LOCK` 会**锁住整个内存总线**（相当于把整条高速公路全封了，无关内存也被堵死）；现代 CPU 结合 MESI 协议改为**只锁特定缓存行**（只封闭施工路段，其他核心照常并行）；
- **MESI 四状态（存在缓存行的 `flag` 位里）**：
  - **M（Modified，已修改）**：只有我这核有，且改脏了，迟早要写回主存；
  - **E（Exclusive，独占）**：只有我这核有，还没改过；下次我直接改就行，不用广播通知别人；
  - **S（Shared，共享）**：多个核都有且一致，可以并发读；谁要写，必须先发广播把别人的副本标成失效；
  - **I（Invalid，已失效）**：别人改过这份数据了，我手里的作废，下次用必须重新加载最新值。

---

## 四、最容易晕的坎：内存序（Memory Order）与指令重排

搞定了原子性和缓存一致性，多线程就绝对安全了吗？**还不够！**

为了榨干性能，**编译器**和 **CPU** 都会在不改变“单线程最终结果”的前提下，偷偷调整指令执行顺序（指令重排）。单线程看不出毛病，放到多线程里就会把业务逻辑彻底打乱。

C++11 屏蔽了不同 CPU 架构的内存屏障差异，把控制权交给了 `std::memory_order`。初学者不需要死记 6 种，先吃透最核心的 **3 种 + 1 组黄金搭配**：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261226212156828.png)

记住下面这句最接地气的口诀：
- **`memory_order_relaxed`（宽松）**：不管顺序，**只保证自己这一步是原子的**。性能最高，适合纯计数器；
- **`memory_order_release`（发布，用于写）**：像一道单向闸门，**禁止上面的读写重排到下面**（防止“因”跑到“果”后面）；
- **`memory_order_acquire`（获取，用于读）**：配对的单向闸门，**禁止下面的读写重排到上面**（防止“果”跑到“因”前面）；
- **`release` + `acquire` 配对**：线程 A 写完普通数据 `payload = 42` 后执行 `ready.store(true, release)`，线程 B 读到 `ready.load(acquire) == true` 时，**100% 保证能看到 `payload == 42`**；
- **`acq_rel` / `seq_cst`**：前者用于既有读又有写的 CAS；后者是默认选项（全局顺序一致），最安全但开销最大。

---

## 五、工程落地：自旋锁、互斥锁四要素与 RocksDB 并发跳表

原子操作并不是为了让你在业务代码里到处写无锁逻辑，而是用来构建**底层高性能组件**的。下面这张图总结了两个最经典的落地场景——**互斥锁的底层原理**与 **RocksDB 风格并发跳表**：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261226212156829.png)

> 完整可编译运行的 C++17 工程已放在 `atomic_operators/` 目录（包含 `spinlock.h`、`lockfree_skiplist.h`、`demo.cpp`、`CMakeLists.txt`）。下面只精选 **4 段最核心的关键代码**，帮你把前面的理论和代码一一对上号。

### 5.1 关键代码 ①：基于 CAS 的 TTAS 自旋锁（`spinlock.h`）

为什么不直接死循环 `compare_exchange`？因为每次 CAS 都会触发缓存行独占写，引发总线失效风暴。**先用 `load(relaxed)` 只读等锁空闲，空闲了再 CAS 抢锁**，同时加上 `_mm_pause()` 降低功耗与流水线惩罚：

```cpp
class TTASSpinLock {
public:
    void lock() {
        for (;;) {
            while (locked_.load(std::memory_order_relaxed)) {
                cpu_relax(); // x86 下为 _mm_pause()
            }
            bool expected = false;
            if (locked_.compare_exchange_weak(
                    expected, true, std::memory_order_acquire, std::memory_order_relaxed)) {
                return; // 抢锁成功，acquire 防止临界区指令上移
            }
        }
    }
    void unlock() { locked_.store(false, std::memory_order_release); } // release 发布临界区修改
private:
    std::atomic<bool> locked_{false};
};
```

### 5.2 关键代码 ②：CAS 无锁循环更新最大值（`demo.cpp`）

`compare_exchange_weak` 是无锁编程的瑞士军刀——失败时会自动把 `cur` 更新为最新值，直接在 `while` 循环里重试即可（允许伪失败，但在循环里比 `strong` 版本开销更低）：

```cpp
std::atomic<int> max_val{0};
auto update_max = [&](int candidate) {
    int cur = max_val.load(std::memory_order_relaxed);
    while (candidate > cur &&
           !max_val.compare_exchange_weak(
               cur, candidate, std::memory_order_release, std::memory_order_relaxed)) {
        // 竞争失败时，cur 已被自动刷新为最新的 max_val，继续比较
    }
};
```

### 5.3 关键代码 ③：Acquire - Release 跨线程同步（`demo.cpp`）

哪怕 `payload` 只是一个普通的 `int`（非原子变量），只要用 `release` 和 `acquire` 配对发布信号，消费者读到信号后就一定能看到 `payload == 42`：

```cpp
int payload = 0;
std::atomic<bool> ready{false};

// 生产者线程
payload = 42;                                 // 因：普通写
ready.store(true, std::memory_order_release); // 果：发布（禁止上面写重排到下面）

// 消费者线程
while (!ready.load(std::memory_order_acquire)) cpu_relax(); // 获取（禁止下面读重排到上面）
CHECK(payload == 42);                                       // 100% 成立
```

### 5.4 关键代码 ④：RocksDB 风格跳表——写加锁、读完全无锁（`lockfree_skiplist.h`）

跳表和红黑树时间复杂度都是 O(log N)，但红黑树插入需要复杂旋转，很难无锁化；跳表只需改写单向 `next` 指针：
- 层高 `max_height_` 是概率优化项，用 `relaxed` 即可；
- 写线程先用 `relaxed` 填好新节点自己的 `next`，最后用 **`release`** 把新节点挂到前驱；
- 读线程全程不加锁，只用 **`acquire`** 读 `next` 指针，就能保证看到一个完整初始化好的节点！

```cpp
// 写线程（多写者之间加 mutex 串行，但不阻塞任何读线程）
for (int i = 0; i < height; ++i) {
    node->SetNextNoBarrier(i, prev[i]->NextNoBarrier(i)); // 尚未发布，relaxed 即可
    prev[i]->SetNext(i, node);                            // release 发布节点
}

// 读线程（全程无锁！）
Node *FindGreaterOrEqual(int key, std::array<Node *, kMaxHeight> *prev) const {
    Node *x = head_;
    int level = max_height_.load(std::memory_order_relaxed) - 1;
    for (;;) {
        Node *next = x->Next(level); // acquire：读到非空指针时，节点内容一定完整可见
        if (next != nullptr && next->key < key) x = next;
        else {
            if (prev) (*prev)[level] = x;
            if (level == 0) return next;
            --level;
        }
    }
}
```

---

## 六、实测数据与新手避坑

在 4 核 Linux 服务器（Ubuntu 24.04 + GCC 13.3）上 Release 编译并运行全部 5 组实验，`-Wall -Wextra` **0 警告**，ASan / UBSan **0 越界、0 泄漏**：

```text
[PASS] counter correctness (unsafe mismatch=0/100 rounds, lock/atomic=100% accurate)
[BENCH] 800000 increments (4 threads)
  std::mutex        : 102.03 ms
  TTASSpinLock      :  96.05 ms (1.06x vs mutex)
  std::atomic       :  15.12 ms (6.75x vs mutex)

[BENCH] False Sharing (2 threads x 10000000 relaxed fetch_add)
  same cache line   : 324.56 ms
  alignas(64) split :  59.24 ms (5.48x faster)

[PASS] memory_order acquire-release sync (5000/5000 rounds)
[PASS] CAS compare_exchange_weak lock-free max (max=40000)
[PASS] ConcurrentSkipList (3 writers x 3000 keys + 2 lock-free readers, 103818 reads)
```

看两组最震撼的数据：
1. **单一计数器场景**：`std::atomic` 仅耗时 **15.12 ms**，比 `std::mutex`（102.03 ms）快了 **6.75 倍**；而高竞争下自旋锁（96.05 ms）和现代自适应互斥锁相差不大，说明**并非所有场景自旋锁都比互斥锁快**；
2. **伪共享优化**：仅仅加了一句 `alignas(64)` 把两个原子变量拆开，耗时就从 **324.56 ms** 降到 **59.24 ms**，白捡 **5.48 倍**性能！

---

## 小结

| 知识点 | 一句话核心总结 | 容易踩的坑 |
| --- | --- | --- |
| **原子操作三要素** | 原子性（不可分割）+ 可见性（缓存同步）+ 顺序性（防重排） | 误以为原子操作只需要保证“不写坏” |
| **缓存行与伪共享** | 最小访问单位 64B，写回策略提升性能 | 无关热点变量挤在同一缓存行导致性能暴跌，需 `alignas(64)` |
| **MESI 协议** | M/E/S/I 四状态 + 总线嗅探 + 锁缓存行 | 现代 CPU 锁的是缓存行而非整条总线 |
| **内存序选择** | 计数用 `relaxed`，同步用 `release-acquire`，拿不准用默认 `seq_cst` | 在 `acquire-release` 场景误用 `relaxed` 导致读到未初始化数据 |
| **工程选型** | 业务首选 `mutex`，单变量用 `atomic`，读多写少可用原子指针跳表 | 业务代码过度手写无锁结构，引入难以排查的 ABA 与内存回收问题 |
