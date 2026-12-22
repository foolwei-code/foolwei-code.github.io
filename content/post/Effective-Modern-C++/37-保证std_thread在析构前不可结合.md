+++
date = '2026-12-22T22:28:00+08:00'
draft = false
title = '从各个方面使std::thread在析构前不可结合'
summary = 'Effective Modern C++ Item37'
weight = 37
+++

# 条款三十七：保证 std::thread 在所有路径上最后都不可结合

`std::thread` 析构时如果仍处于**可结合（joinable）**状态，程序直接 `std::terminate`。而 `return`、`break`、`continue`、`goto`、异常……离开作用域的路径很多，手动保证每条路径都 `join/detach` 几乎不可能。标准做法是用一个 RAII 类，在析构函数里兜底。

---

## 可结合 vs 不可结合

| 状态 | 说明 |
|---|---|
| 可结合 | 对应一个正在运行或可运行的线程 |
| 不可结合 | 默认构造的 `std::thread` |
| 不可结合 | 被移动走的 `std::thread` |
| 不可结合 | 已 `join` 的 `std::thread` |
| 不可结合 | 已 `detach` 的 `std::thread` |

可结合的 `std::thread` 析构 → `std::terminate`。标准委员会认为这比"隐式 join"和"隐式 detach"都好：

- **隐式 join**：析构函数里等线程结束，可能让程序莫名其妙卡住
- **隐式 detach**：线程继续运行，访问已经销毁的局部变量（比如按引用捕获的 `goodVals`），栈内存被复用后产生极难调试的未定义行为

---

## 反例：doWork

```cpp
bool doWork(std::function<bool(int)> filter, int maxVal = 10'000'000)
{
    std::vector<int> goodVals;

    std::thread t([&filter, maxVal, &goodVals] {
        for (auto i = 0; i <= maxVal; ++i)
            if (filter(i)) goodVals.push_back(i);
    });

    auto nh = t.native_handle();   // 设置线程优先级等
    // ...

    if (conditionsAreSatisfied()) {
        t.join();
        performComputation(goodVals);
        return true;
    }
    return false;                  // t 仍可结合 → 析构 → terminate
}
```

如果 `conditionsAreSatisfied()` 返回 `false` 或抛异常，`t` 没被 `join` 也没被 `detach`，离开作用域就终止程序。

---

## ThreadRAII

```cpp
class ThreadRAII {
public:
    enum class DtorAction { join, detach };

    ThreadRAII(std::thread&& t, DtorAction a)
        : action(a), t(std::move(t)) {}

    ~ThreadRAII()
    {
        if (t.joinable()) {
            if (action == DtorAction::join) t.join();
            else                            t.detach();
        }
    }

    ThreadRAII(ThreadRAII&&) = default;
    ThreadRAII& operator=(ThreadRAII&&) = default;

    std::thread& get() { return t; }

private:
    DtorAction action;
    std::thread t;      // 最后声明
};
```

几个设计点：

1. 构造函数只接受 `std::thread&&`（`std::thread` 不可拷贝）
2. 析构前必须检查 `joinable()`，因为客户端可能已经通过 `get()` 把线程 `join/detach` 或移走；在不可结合的 `std::thread` 上调 `join/detach` 是未定义行为
3. `t` **最后声明**：保证前面所有成员都初始化完，线程才开始跑，避免线程访问未初始化成员
4. 析构里检查 `joinable()` 与调用 `join/detach` 之间没有竞态：析构期间不应有其他线程操作这个对象
5. 声明了析构函数会抑制移动操作生成，所以显式 `= default` 恢复移动

用法：

```cpp
bool doWork(std::function<bool(int)> filter, int maxVal = 10'000'000)
{
    std::vector<int> goodVals;

    ThreadRAII t(
        std::thread([&filter, maxVal, &goodVals] {
            for (auto i = 0; i <= maxVal; ++i)
                if (filter(i)) goodVals.push_back(i);
        }),
        ThreadRAII::DtorAction::join
    );

    auto nh = t.get().native_handle();
    // ...

    if (conditionsAreSatisfied()) {
        t.get().join();
        performComputation(goodVals);
        return true;
    }
    return false;     // 析构时自动 join
}
```

选 `join` 还是 `detach` 是两害相权：`detach` 可能访问已销毁的栈数据（未定义行为），`join` 可能卡住（如果线程永远不结束）。更好的办法是让线程可被通知提前退出，但 C++11 没有可中断线程，需要自己实现。

---

## std::thread 接口速查

| 成员 | 作用 |
|---|---|
| `joinable()` | 是否对应一个可结合线程 |
| `join()` | 阻塞等待线程结束；不可结合时抛 `std::system_error` |
| `detach()` | 分离线程，之后 `joinable()` 为 false |
| `get_id()` | 线程 id；不可结合时返回默认 `id` |
| `native_handle()` | 平台原生句柄 |
| `hardware_concurrency()` | 静态函数，硬件线程数提示 |
| `swap()` / 移动赋值 | 交换句柄 |

---

## 为什么设计成 terminate

标准委员会考虑过三种析构行为：

| 方案 | 后果 |
|---|---|
| 隐式 join | 析构可能无限阻塞，且没人知道在等什么 |
| 隐式 detach | 线程继续使用栈上的局部变量，销毁后访问即 UB |
| 直接 terminate | 程序员立刻看到问题，无法悄悄留下悬空线程 |

`std::terminate` 虽然粗暴，但把"线程生命周期没管好"的错误暴露在最明显的地方。RAII 包装则把"必须处理"变成"自动处理"。

---

## 异常路径也要覆盖

```cpp
void work()
{
    ThreadRAII t(std::thread(doAsync), ThreadRAII::DtorAction::join);
    mayThrow();               // 抛异常：t 析构自动 join，不会 terminate
    t.get().join();           // 正常路径手动 join
}
```

因为 `ThreadRAII` 的析构在所有路径执行，包括异常栈展开路径，所以比在每个 `return` 前手写 `join` 可靠得多。

---

## 让线程能提前退出

`join` 卡住的根源是线程不结束。可通知的退出模式：

```cpp
std::atomic<bool> stop(false);

ThreadRAII t(std::thread([&stop] {
    while (!stop.load(std::memory_order_relaxed)) {
        doChunk();
    }
}), ThreadRAII::DtorAction::join);

// 收尾前先通知
stop.store(true, std::memory_order_relaxed);
```

C++20 的 `std::jthread` + `std::stop_token` 把这种模式标准化了：

```cpp
std::jthread jt([](std::stop_token st) {
    while (!st.stop_requested()) doChunk();
});
// 析构自动 request_stop + join
```

---

## detach 的安全做法

如果确实要 detach，线程只能访问**不依赖调用方栈帧**的数据：

```cpp
auto data = std::make_shared<Data>();
std::thread([data] { process(*data); }).detach();   // shared_ptr 副本保证 Data 存活
```

按值捕获 `shared_ptr`、`string` 等拥有所有权的对象；不要按引用捕获局部变量，也不要捕获 `this` 后让对象先销毁。

---

## 常见错误清单

1. 构造后忘记 `join`/`detach`，正常路径也可能 terminate
2. 对同一线程 `join` 两次，或 `join` 后又 `detach`
3. `detach` 后仍通过引用访问局部变量
4. 线程启动时成员还没初始化完（`std::thread` 成员不是最后声明）
5. `ThreadRAII` 声明了析构却忘了 `= default` 移动操作，导致无法放进容器或返回
6. 在析构函数里对不可结合的 `std::thread` 调 `join`/`detach`（UB）

---

## 记住

- 保证 `std::thread` 在所有路径离开作用域时都不可结合
- 析构时 `join` 可能卡住，`detach` 可能访问悬空数据——用 RAII 兜底并想清楚选哪个
- 声明 `std::thread` 成员时放在最后
- 声明了析构的 RAII 类要显式 `= default` 移动操作
