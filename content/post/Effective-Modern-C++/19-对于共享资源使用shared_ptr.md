+++
date = '2026-12-22T22:10:00+08:00'
draft = false
title = '对于共享资源使用std::shared_ptr'
summary = 'Effective Modern C++ Item19'
weight = 19
+++

# 条款十九：对于共享资源使用 std::shared_ptr

`std::shared_ptr` 用引用计数实现**共享所有权**：最后一个指向对象的 `shared_ptr` 消失时，对象确定性地析构。代价是两倍于原始指针的大小、一个堆上的控制块、原子引用计数；用错（从同一个裸指针构造两次）则是未定义行为。

---

![图 19-1 shared_ptr 的对象、控制块与引用计数](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222233657730.png)

## 引用计数怎么工作

- 拷贝构造 / 拷贝赋值：引用计数 +1
- 析构：引用计数 -1，减到 0 时销毁对象
- **移动构造 / 移动赋值：不碰引用计数**，所以移动比拷贝快

```cpp
std::shared_ptr<Widget> sp1 = std::make_shared<Widget>();
auto sp2 = sp1;                  // 拷贝：计数 1 -> 2
auto sp3 = std::move(sp1);       // 移动：sp1 变空，计数不变
```

---

## 开销都在哪

| 开销 | 说明 |
|---|---|
| 对象大小 | 通常两个指针：一个指向对象，一个指向控制块 |
| 控制块 | 动态分配，含引用计数、删除器拷贝、分配器拷贝，可能还有 weak count |
| 原子操作 | 引用计数的增减是原子的，多线程安全 |
| 间接层 | 控制块用继承甚至虚函数保证对象被正确销毁 |

控制块通常只有几个 word；用 `make_shared` 时对象和控制块一次分配，额外开销很小。解引用不比裸指针慢。如果不需要共享所有权，仍应优先 `unique_ptr`——`unique_ptr` 可以随时升级为 `shared_ptr`，反过来不行。

---

## 删除器不是类型的一部分

```cpp
auto del1 = [](Widget* p) { /* ... */ delete p; };
auto del2 = [](Widget* p) { /* ... */ delete p; };

std::shared_ptr<Widget> sp1(new Widget, del1);
std::shared_ptr<Widget> sp2(new Widget, del2);   // 同一类型！

std::vector<std::shared_ptr<Widget>> v{sp1, sp2};
```

`unique_ptr` 把删除器写进类型里，不同删除器就是不同类型；`shared_ptr` 把删除器藏在控制块里，类型始终是 `std::shared_ptr<Widget>`。删除器再大也不改变 `shared_ptr` 本身的大小——大的是堆上的控制块。

---

## 控制块何时创建（关键）

- **`std::make_shared`**：总是创建新控制块（对象是新建的）
- **从 `unique_ptr`（或 `auto_ptr`）构造 `shared_ptr`**：创建控制块，并接管所有权
- **从裸指针构造 `shared_ptr`**：创建控制块
- **从另一个 `shared_ptr` / `weak_ptr` 拷贝或构造**：共享已有控制块

所以，**同一个裸指针不能拿来构造两个 `shared_ptr`**：

```cpp
auto pw = new Widget;
std::shared_ptr<Widget> spw1(pw, loggingDel);   // 控制块 A
std::shared_ptr<Widget> spw2(pw, loggingDel);   // 控制块 B —— 未定义行为！
```

两个控制块各有一份计数，最终各自减到 0，`*pw` 被析构两次。

两条规矩：

1. 尽量用 `make_shared`，别传裸指针
2. 必须传裸指针时，直接写 `new Widget`，不要先存进变量，避免之后又拿这个变量构造第二个 `shared_ptr`

```cpp
std::shared_ptr<Widget> spw1(new Widget, loggingDel);
std::shared_ptr<Widget> spw2(spw1);            // 共享同一控制块
```

---

## this 指针与 enable_shared_from_this

成员函数里想把 `this` 交给 `shared_ptr`，直接 `shared_ptr<Widget>(this)` 会新建控制块，同样会重复析构。正确做法是继承 `std::enable_shared_from_this`：

```cpp
class Widget : public std::enable_shared_from_this<Widget> {
public:
    void process()
    {
        // 处理 ...
        processedWidgets.emplace_back(shared_from_this());
    }
};
```

`shared_from_this()` 会找到当前对象已有的控制块并共享它。前提是对象**已经**由某个 `shared_ptr` 管理，否则行为未定义（通常抛 `std::bad_weak_ptr`）。通常把构造函数设为 private，提供返回 `shared_ptr` 的静态工厂：

```cpp
class Widget : public std::enable_shared_from_this<Widget> {
public:
    template<typename... Ts>
    static std::shared_ptr<Widget> create(Ts&&... params);

private:
    Widget(...);       // 只能通过 create 创建
};
```

---

## 其他边界

- `shared_ptr` 没有 `T[]` 特化，不要拿它管理数组（没有 `operator[]`，基类转换也有问题）；数组用 `std::vector` / `std::array`，或 `unique_ptr<T[]>`
- `shared_ptr` 可以转成 `weak_ptr` 打破循环引用（条款 20）

---

## 控制块里到底有什么

典型实现中，控制块包含：

- **强引用计数**（`shared_ptr` 的数量）
- **弱引用计数**（`weak_ptr` 的数量）
- **删除器**的拷贝（类型擦除后保存）
- **分配器**的拷贝（如果用了 `allocate_shared`）
- 对象本身（仅 `make_shared` 时，对象与控制块一次分配）

`shared_ptr` 本体通常只有两个指针：一个指向对象，一个指向控制块。所以 `sizeof(shared_ptr<T>)` 一般是裸指针的两倍，与 `T` 无关。

## 线程安全边界

- 多个 `shared_ptr` **实例**指向同一对象时，拷贝/析构/赋值对控制块计数的操作是原子的，线程安全
- 同一个 `shared_ptr` **对象**被多个线程同时读写（比如一个线程 reset、另一个线程拷贝）是数据竞争，需要外部同步
- `shared_ptr` 保护的是对象的**生命周期**，不是对象内容；多个线程通过 `shared_ptr` 访问同一对象仍需锁或原子操作

```cpp
std::shared_ptr<Widget> g;          // 全局
// 线程 A: g = std::make_shared<Widget>();
// 线程 B: auto p = g;              // 竞争！需要 mutex 或 std::atomic<std::shared_ptr<Widget>>（C++20）
```

## aliasing constructor：指向成员但共享所有权

```cpp
struct Node { Widget w; };

auto node = std::make_shared<Node>();
std::shared_ptr<Widget> pw(node, &node->w);   // 指向 node->w，但共享 node 的控制块
```

`pw` 不管理 `w` 的生命周期，只保证 `node` 活着；常用于把大对象的成员/内部缓冲区安全地交给调用方，而不用复制。

## enable_shared_from_this 的注意点

- 对象必须**已经**被 `shared_ptr` 管理，调用 `shared_from_this()` 才合法；在构造函数里调用会抛 `std::bad_weak_ptr`
- 推荐把构造函数设为 private，提供返回 `shared_ptr` 的静态工厂，避免栈对象或裸指针对象误用
- C++17 增加了 `weak_from_this()`，返回 `weak_ptr`，不增加强引用计数

## 不要用它管理数组

`std::shared_ptr<T[]>` 在 C++17 之前不存在；C++17 有数组特化但支持有限。数组请用 `std::vector`、`std::array`，或者 `std::unique_ptr<T[]>`。给 `shared_ptr<T>` 传 `delete[]` 的自定义删除器虽然能编译，但没有 `operator[]`、基类转换也有问题，是坏主意。

## 记住

- `std::shared_ptr` 为共享所有权的资源提供自动、确定性的生命周期管理
- 比 `unique_ptr` 大两倍，有控制块开销和原子引用计数操作
- 删除器类型不影响 `shared_ptr` 的类型
- 避免从裸指针变量构造 `shared_ptr`；需要 `this` 时用 `enable_shared_from_this`
