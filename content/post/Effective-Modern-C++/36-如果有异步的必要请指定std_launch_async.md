+++
date = '2026-12-22T22:27:00+08:00'
draft = false
title = '如果有异步的必要请指定std_launch_async'
summary = 'Effective Modern C++ Item36'
weight = 36
+++

# 条款三十六：如果确实需要异步，请指定 std::launch::async

`std::async` 的默认启动策略不是"异步"，而是 `async | deferred`：可能开新线程，也可能推迟到 `get()/wait()` 时在调用线程同步执行。不指定 `std::launch::async`，你就不能确定任务是否并发、在哪个线程执行、甚至是否会执行。

---

![图 36-1 std::async 的默认策略与 wait_for 死循环](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222235600566.png)

## 两种启动策略

| 策略 | 行为 |
|---|---|
| `std::launch::async` | 必须异步执行，在另一个线程 |
| `std::launch::deferred` | 推迟到对 future 调用 `get()` 或 `wait()` 时才在调用线程同步执行；不调用就永远不执行 |

默认策略是二者的按位或：

```cpp
auto fut1 = std::async(f);                               // 默认：async | deferred
auto fut2 = std::async(std::launch::async | std::launch::deferred, f);  // 等价
```

默认策略的好处是库可以灵活调度、避免资源超额；坏处是**一切都不确定**：

- 不知道 `f` 是否与当前线程并发执行
- 不知道 `f` 在哪个线程执行
- 不知道 `f` 是否会被执行（如果没有任何路径调用 `get()/wait()`）
- `thread_local` 变量属于哪个线程不确定

---

## 坑一：wait_for 死循环

```cpp
using namespace std::literals;

void f() { std::this_thread::sleep_for(1s); }

auto fut = std::async(f);

while (fut.wait_for(100ms) != std::future_status::ready) {
    // 等 f 完成……
}
```

如果 `f` 被推迟执行，`wait_for` 每次都立刻返回 `std::future_status::deferred`，永远不等于 `ready`，循环永不结束。机器空闲时通常不会触发，一旦资源紧张（线程耗尽、超额）任务被推迟，线上就卡死。

正确写法是先探测是否 deferred：

```cpp
auto fut = std::async(f);

if (fut.wait_for(0s) == std::future_status::deferred) {
    fut.wait();          // 或 fut.get()：在调用线程同步执行
} else {
    while (fut.wait_for(100ms) != std::future_status::ready) {
        // 做其他事
    }
}
```

---

## 坑二：future 析构可能阻塞

`std::async(std::launch::async, f)` 返回的 future 析构时，如果任务还没完成，析构函数会**等待**任务结束（因为它是最后一个引用共享状态的 future）。这会让"看似异步"的代码在作用域结束时卡住。

---

## 需要真异步就明确写出来

```cpp
auto fut = std::async(std::launch::async, f);
```

封装一个默认走 `async` 的辅助函数：

```cpp
// C++11
template<typename F, typename... Ts>
inline
std::future<typename std::result_of<F(Ts...)>::type>
reallyAsync(F&& f, Ts&&... params)
{
    return std::async(std::launch::async,
                      std::forward<F>(f),
                      std::forward<Ts>(params)...);
}

// C++14：返回类型直接推导
template<typename F, typename... Ts>
inline auto reallyAsync(F&& f, Ts&&... params)
{
    return std::async(std::launch::async,
                      std::forward<F>(f),
                      std::forward<Ts>(params)...);
}
```

> C++17 起 `std::result_of` 被 `std::invoke_result` 取代，新代码可以用 `std::invoke_result_t<F, Ts...>`。

---

## 什么时候默认策略可以接受

同时满足以下条件时，不指定策略也没问题：

- 任务不需要和 `get()/wait()` 的线程并行
- 不关心访问哪个线程的 `thread_local`
- 保证所有路径都会调用 `get()/wait()`，或任务不执行也无所谓
- 使用 `wait_for/wait_until` 时考虑了 `deferred` 状态

否则，显式传 `std::launch::async`。

---

## wait_for 为什么永远等不到

`std::future_status` 有三个值：`ready`、`timeout`、`deferred`。对 deferred 的 future 调 `wait_for(100ms)`，标准规定它**立即返回 `deferred`**，不会等待 100ms，也不会执行任务。所以 `while (wait_for(100ms) != ready)` 会空转成死循环。修复模板：

```cpp
auto fut = std::async(f);

if (fut.wait_for(0s) == std::future_status::deferred) {
    fut.wait();          // 在当前线程同步执行 f
} else {
    while (fut.wait_for(100ms) != std::future_status::ready) {
        // 轮询期间做别的事
    }
    auto result = fut.get();
}
```

---

## future 析构阻塞的实测

```cpp
auto start = std::chrono::steady_clock::now();
{
    auto fut = std::async(std::launch::async, [] {
        std::this_thread::sleep_for(std::chrono::seconds(2));
        return 42;
    });
    // 不等结果直接离开作用域
}   // 这里阻塞约 2 秒：fut 是最后一个引用共享状态的 future
auto cost = std::chrono::steady_clock::now() - start;
```

这是 `launch::async` 的 future 的"隐式 join"。如果不想在析构时等待、又需要任务在后台跑完，可以把任务交给 `packaged_task` + 自行管理的 `std::thread`（记得 `join`/`detach`），或者把 future 移到生命周期更长的对象里。

---

## 为什么默认策略会"不确定"

标准把默认策略定义为 `async | deferred`，把选择权交给实现：资源允许时开新线程，资源紧张时推迟执行。这样库可以避免无谓的线程创建，但也意味着：

- 任务是否真的并发执行不确定
- 在哪个线程执行不确定（`thread_local` 归属不确定）
- 如果不调用 `get()/wait()`，deferred 任务根本不会运行

需要"一定会执行"或"一定并发"时，都必须显式指定策略。

---

## launch::async 的失败模式

`std::async(std::launch::async, f)` 可能因为无法创建线程而抛出 `std::system_error`（错误码通常是 `std::errc::resource_unavailable_try_again`）。需要降级时：

```cpp
std::future<int> fut;
try {
    fut = std::async(std::launch::async, compute);
} catch (const std::system_error& e) {
    // 线程资源不足：退回当前线程执行
    fut = std::async(std::launch::deferred, compute);
}
```

---

## C++17/20 的 reallyAsync

```cpp
template<typename F, typename... Ts>
auto reallyAsync(F&& f, Ts&&... params)
{
    return std::async(std::launch::async,
                      std::forward<F>(f),
                      std::forward<Ts>(params)...);
}
```

C++14 的 `auto` 返回类型已经足够；如果坚持写返回类型，C++17 起用 `std::invoke_result_t<F, Ts...>` 而不是已弃用的 `std::result_of`。

---

## 默认策略可接受的判断清单

- 不要求任务与调用线程并发
- 不依赖 `thread_local`
- 所有路径都会调用 `get()/wait()`（或者任务不执行也没关系）
- 使用 `wait_for/wait_until` 时专门处理了 `deferred`
- 能接受 future 析构时的潜在阻塞

---

## 记住

- `std::async` 默认策略是 `async | deferred`，不保证异步
- 默认策略让 `thread_local`、任务是否执行、超时等待逻辑都变得不确定
- 确实需要异步时指定 `std::launch::async`
- 最后一个引用 async 任务共享状态的 future 析构时可能阻塞等待任务完成
