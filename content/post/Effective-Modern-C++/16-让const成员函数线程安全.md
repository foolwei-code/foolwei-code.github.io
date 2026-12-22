+++
date = '2026-12-22T22:07:00+08:00'
draft = false
title = '让const成员函数线程安全'
summary = 'Effective Modern C++ Item16'
weight = 16
+++

# 条款十六：让 const 成员函数线程安全

`const` 成员函数在语义上是"只读"，于是调用方默认它可以被多个线程同时调用。但为了缓存而加的 `mutable` 成员让"只读"变成了"偷偷写"——多个线程同时调用就是数据竞争，行为未定义。`const` 正确不代表线程安全。

---

## 缓存引发的数据竞争

```cpp
class Polynomial {
public:
    using RootsType = std::vector<double>;

    RootsType roots() const
    {
        if (!rootsAreValid) {
            // 计算根，存入 rootVals
            rootsAreValid = true;
        }
        return rootVals;
    }

private:
    mutable bool rootsAreValid{ false };
    mutable RootsType rootVals{};
};
```

两个线程同时调用 `p.roots()`，都可能读写 `rootsAreValid` 和 `rootVals`，没有任何同步——数据竞争，未定义行为。`mutable` 本身没错，错在缺少互斥。

---

## 方案一：mutex

```cpp
class Polynomial {
public:
    using RootsType = std::vector<double>;

    RootsType roots() const
    {
        std::lock_guard<std::mutex> g(m);
        if (!rootsAreValid) {
            // 计算根
            rootsAreValid = true;
        }
        return rootVals;
    }

private:
    mutable std::mutex m;                 // 加锁/解锁是非 const 操作
    mutable bool rootsAreValid{ false };
    mutable RootsType rootVals{};
};
```

注意副作用：`std::mutex` 既不可拷贝也不可移动，含有它的类也就既不可拷贝也不可移动。`std::atomic` 同样不可拷贝、不可移动。

---

## 方案二：atomic（只适合单个变量）

如果只是统计调用次数，一个原子计数器比互斥量轻得多：

```cpp
class Point {
public:
    double distanceFromOrigin() const noexcept
    {
        ++callCount;
        return std::sqrt(x * x + y * y);
    }

private:
    mutable std::atomic<unsigned> callCount{ 0 };
    double x, y;
};
```

但**两个原子变量拼不出一个原子操作**。想缓存一个昂贵计算结果：

```cpp
class Widget {
public:
    int magicValue() const
    {
        if (cacheValid) return cachedValue;
        auto val1 = expensiveComputation1();
        auto val2 = expensiveComputation2();
        cachedValue = val1 + val2;     // 第一步
        cacheValid = true;             // 第二步
        return cachedValue;
    }

private:
    mutable std::atomic<bool> cacheValid{ false };
    mutable std::atomic<int> cachedValue;
};
```

问题：线程 A 刚看到 `cacheValid == false` 开始算，线程 B 也看到 `false` 跟着算一遍——重复计算，缓存白做。把两步顺序对调更糟：

```cpp
cacheValid = true;                     // 先置位
return cachedValue = val1 + val2;      // 后写值
```

线程 B 可能看到 `cacheValid == true`，却读到还没写入的 `cachedValue`，返回错误结果。

结论：**要同步的是单个变量或内存位置，用 `std::atomic`；要作为一个整体同步多个变量，用互斥量。**

```cpp
class Widget {
public:
    int magicValue() const
    {
        std::lock_guard<std::mutex> guard(m);
        if (cacheValid) return cachedValue;
        auto val1 = expensiveComputation1();
        auto val2 = expensiveComputation2();
        cachedValue = val1 + val2;
        cacheValid = true;
        return cachedValue;
    }

private:
    mutable std::mutex m;
    mutable int cachedValue;
    mutable bool cacheValid{ false };
};
```

---

## 一次性初始化：call_once 比手写锁更稳

缓存初始化用 `mutex + bool` 也能做，但容易写出"双重检查锁定"这种有竞态的代码。标准库给了 `std::call_once` + `std::once_flag`：

```cpp
class Widget {
public:
    void init() const
    {
        std::call_once(initFlag, [] {
            // 只执行一次的初始化
        });
    }
private:
    mutable std::once_flag initFlag;
};
```

`call_once` 保证多个线程同时调用时只有一个线程执行，其他线程阻塞到初始化完成；即使初始化函数抛异常，下一次调用还会重试。

## 读写锁：C++17 的 shared_mutex

`const` 成员函数通常只读。如果读多写少，`std::mutex` 会把读也串行化，C++17 的 `std::shared_mutex` 允许共享读、独占写：

```cpp
class Config {
public:
    std::string get() const
    {
        std::shared_lock<std::shared_mutex> lk(m);   // 多个读者可同时持有
        return value;
    }
    void set(std::string v)
    {
        std::unique_lock<std::shared_mutex> lk(m);   // 写者独占
        value = std::move(v);
    }
private:
    mutable std::shared_mutex m;
    std::string value;
};
```

## 几个容易忽略的点

- **不要在持锁时调用未知回调**：回调里可能再次获取同一把锁或等待其他锁，造成死锁
- **锁的粒度**：只保护真正共享的数据；计算和 I/O 放在锁外
- **`const` 不是线程安全的同义词**：编译器不会因为函数是 `const` 就加同步，`mutable` 成员的写操作需要你自己保护
- **含 mutex/atomic 的类不可拷贝不可移动**：如果还需要拷贝语义，用 `shared_ptr` 指向状态或把同步设施放 Pimpl 里
- **原子不等于线程安全**：`std::atomic<int>` 的 `++` 是原子的，但"先读后写"的业务逻辑（比如 `if (x < 10) ++x;`）仍然需要锁或 CAS 循环

## 检查清单

| 问题 | 处理 |
|---|---|
| 多个线程同时调用 `const` 函数 | mutex / shared_mutex / atomic |
| 只初始化一次 | `std::call_once` |
| 只统计次数或单个标志 | `std::atomic` |
| 需要整体一致地更新多个字段 | mutex |
| 读多写少 | `std::shared_mutex`（C++17） |

## 记住

- 除非能确定不会在并发上下文中使用，否则要让 `const` 成员函数线程安全
- `std::atomic` 可能比互斥量开销小，但只适用于单个变量或内存位置
- `std::mutex`、`std::atomic` 都不可拷贝不可移动，加入类中会连带禁掉类的拷贝和移动
