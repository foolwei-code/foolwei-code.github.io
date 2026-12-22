+++
date = '2026-12-22T22:31:00+08:00'
draft = false
title = '并发使用atomic特殊内存使用volatile'
summary = 'Effective Modern C++ Item40'
weight = 40
+++

# 条款四十：并发用 std::atomic，特殊内存用 volatile

这两个关键字经常被混为一谈，其实服务的是两个完全不同的目标：`std::atomic` 解决**多线程并发**下的原子性与内存序；`volatile` 解决**特殊内存**（内存映射 I/O、共享内存寄存器）不被编译器优化掉。`volatile` 对并发没有任何保证，`std::atomic` 对特殊内存也不适用。

---

![图 40-1 std::atomic 与 volatile 的分工](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222235610400.png)

## std::atomic：操作不可分割

```cpp
std::atomic<int> ai(0);
ai = 10;              // 原子写
std::cout << ai;      // 原子读（但整条语句不是原子的）
++ai;                 // 原子读-改-写
--ai;                 // 原子读-改-写
```

其他线程读 `ai`，只可能看到 0、10、11 这些中间状态之一，不会看到写了一半的值。

注意 `std::cout << ai;` 只保证**读 `ai`** 这一步是原子的；读完之后到输出之前，`ai` 可能已被别的线程改掉。原子性的作用范围仅限于那一次访问。

读-改-写（RMW）操作（`++`、`--`、`fetch_add`、`compare_exchange`）整体原子执行，这是 `std::atomic` 最有价值的地方。

---

## volatile：并发下什么也不保证

```cpp
volatile int vi(0);
vi = 10;
std::cout << vi;
++vi;
--vi;
```

其他线程可能读到 -12、68、4090727 等任意值——因为 `++vi` 是"读、加、写"三步，`volatile` 不保证这三步不可分割，多线程同时读写就是数据竞争，未定义行为。

```cpp
std::atomic<int> ac(0);
volatile int vc(0);

// 两个线程各自执行：
++ac;    ++ac;    ++vc;    ++vc;
```

结果：`ac` 一定是 2；`vc` 可能是 1（两个线程都读到 0，各自加一写回 1）。

---

## volatile 也不阻止重排

```cpp
std::atomic<bool> valAvailable(false);
auto imptValue = computeImportantValue();
valAvailable = true;              // 告诉其他线程：值可用了
```

人类知道 `imptValue` 必须先于 `valAvailable` 对其他线程可见，但编译器只看到两个互不相关的赋值，可以重排；硬件也可能重排。`std::atomic` 的写操作默认是**顺序一致性**（sequential consistency），保证它之前的操作不会被排到它后面。

把 `valAvailable` 换成 `volatile bool`，这个保证就没了：其他线程可能先看到标志位变成 true，却读到旧的 `imptValue`。

> C++11 还支持 `memory_order_relaxed` 等更弱的内存序，性能更好但极难写对，专家也会翻车；一般代码坚持默认的顺序一致性。

---

## volatile 真正管什么：特殊内存

普通内存的假设是：写入后值一直保持到被覆盖。于是编译器可以优化掉**冗余读**和**无用写**：

```cpp
auto y = x;    // 读 x
y = x;         // 再读 x —— 编译器可以删掉这次赋值

x = 10;        // 写 x
x = 20;        // 再写 x —— 编译器可以删掉第一次写
```

对内存映射 I/O 就不行：

- `x` 是温度传感器数据寄存器：两次读之间温度可能变了，第二次读不能省
- `x` 是无线电控制端口：写 10 和写 20 是两条不同指令，第一条不能省

`volatile` 就是告诉编译器："这块内存不正常，不要对它做任何优化。"

```cpp
volatile int x;
auto y = x;    // 读 x，保留
y = x;         // 再读 x，保留
x = 10;        // 写 x，保留
x = 20;        // 再写 x，保留
```

（顺带：`auto y = x;` 中 `y` 的类型是 `int`，不是 `volatile int`——auto 会去掉顶层 cv 限定。但编译器仍必须保留对 `x` 的两次读取。）

---

## 为什么 atomic 不能用于特殊内存

`std::atomic` 的拷贝构造和拷贝赋值是 `delete` 的：

```cpp
std::atomic<int> x;
auto y = x;      // 错误
y = x;           // 错误
```

必须显式 `load/store`：

```cpp
std::atomic<int> y(x.load());
y.store(x.load());
```

编译器可以把两次 `x.load()` 优化成从寄存器读一次——对普通并发变量没问题，对特殊内存就丢了两次真实读取。所以特殊内存用 `volatile`，不用 `atomic`。

---

## 两者可以组合

```cpp
volatile std::atomic<int> vai;    // 操作原子，且不会被优化掉
```

适合"映射到 I/O 位置、又被多个线程并发访问"的变量。

---

## 内存序：从宽松到严格

| 内存序 | 含义 | 典型用途 |
|---|---|---|
| `memory_order_relaxed` | 只保证该原子操作本身不可分割，不提供跨线程顺序 | 计数器、统计 |
| `memory_order_acquire` | 读操作：之后的读写不能重排到它前面 | 读标志位后读数据 |
| `memory_order_release` | 写操作：之前的读写不能重排到它后面 | 写数据后置标志位 |
| `memory_order_acq_rel` | 读-改-写同时具备 acquire 和 release | 引用计数、自旋锁 |
| `memory_order_seq_cst` | 全局单一顺序（默认） | 一般代码 |

```cpp
std::atomic<bool> ready(false);
int data = 0;

// 线程 A
data = 42;
ready.store(true, std::memory_order_release);

// 线程 B
while (!ready.load(std::memory_order_acquire)) { }
assert(data == 42);     // 保证可见
```

`std::atomic` 默认 `seq_cst` 更强但更慢；`relaxed` 适合"只计数、不需要同步其他数据"的场景。除非你能量化收益并证明正确性，否则用默认值。

---

## atomic 的常用接口

```cpp
std::atomic<int> a(0);
a.store(1);                          // 写
int v = a.load();                    // 读
int old = a.exchange(2);             // 原子交换，返回旧值
a.fetch_add(1);                      // 原子加，返回旧值
a.fetch_sub(1);                      // 原子减
bool ok = a.compare_exchange_strong(expected, desired);   // CAS
```

- `compare_exchange_weak` 可能虚假失败（spurious failure），适合循环里用；`strong` 不会
- `std::atomic_flag` 保证无锁，是自旋锁和一次性标志的基础
- `std::atomic<T*>`、`std::atomic<bool>`、整数特化，C++20 还有 `std::atomic<std::shared_ptr<T>>`
- 自定义类型要放进 `std::atomic<T>` 必须可平凡拷贝，并可用 `is_always_lock_free` 检查是否无锁

---

## 编译器的可见行为

```cpp
volatile int v = 0;
int y = v;      // 保留一次读
y = v;          // 再读一次，保留
v = 10;         // 保留写
v = 20;         // 保留第二次写，不会合并
```

普通 `int` 的冗余读写会被优化掉；`volatile` 强制每次访问都生成实际指令。而 `std::atomic` 生成的是带内存屏障或锁前缀的指令（如 x86 上的 `lock xadd`），保证多核下的原子性。

---

## 常见误解

1. **"volatile 能保证多线程可见性"**：错。它只约束编译器优化，不产生跨核同步，也不阻止 CPU 重排；`++vi` 在汇编里是 load-add-store 三条指令，线程交错时仍会丢更新
2. **"atomic 适合 MMIO"**：错。`atomic` 的访问可能被合并或缓存，且不可拷贝，不适合映射到设备的特殊内存
3. **"volatile 就是原子"**：错。`volatile` 只保证单次读写不被优化掉，不保证复合操作不可分割
4. **"atomic 一定无锁"**：不一定，大类型可能用锁实现；可用 `std::atomic<T>::is_always_lock_free` 检查
5. **"atomic 默认就够快"**：`seq_cst` 在强序架构（x86）开销相对小，但在 ARM 上屏障明显；需要优化时再考虑弱内存序

---

## 双检锁：为什么 volatile 不行

```cpp
// 错误：volatile 版本
Widget* widget = nullptr;
volatile bool inited = false;

Widget* getWidget()
{
    if (!inited) {                  // 第一次检查
        std::lock_guard<std::mutex> lk(m);
        if (!inited) {
            widget = new Widget;    // ① 构造
            inited = true;          // ② 置标志：可能被重排到 ① 前面
        }
    }
    return widget;
}
```

其他线程可能看到 `inited == true` 却拿到半构造的 `widget`。C++11 起直接用局部静态或 `std::call_once`：

```cpp
Widget& getWidget()
{
    static Widget w;      // 局部静态：线程安全的一次性初始化（C++11 起标准保证）
    return w;
}
```

它们内部使用 acquire/release 语义，不需要手写 `volatile`。

---

## 记住

- `std::atomic` 用于多线程并发访问，保证原子性并限制重排
- `volatile` 用于特殊内存，防止编译器消除冗余读写；对并发没有任何保证
- `std::atomic` 不可拷贝/移动，读写要用 `load/store`
- 需要时可写 `volatile std::atomic<T>`
