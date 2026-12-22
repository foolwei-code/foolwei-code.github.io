+++
date = '2026-12-22T22:30:00+08:00'
draft = false
title = '考虑对单次事件通信使用void的future'
summary = 'Effective Modern C++ Item39'
weight = 39
+++

# 条款三十九：单次事件通信，考虑使用 void 的 future

一个线程（检测任务）通知另一个线程（反应任务）"事件发生了"，有哪些办法？条件变量要配一个多余的互斥锁，还有通知丢失和虚假唤醒问题；`atomic<bool>` 标志要忙等；把两者拼起来能工作但很别扭。`std::promise<void>` + `std::future<void>` 把这件事变成一次性的"写入-等待"，没有锁、没有轮询、没有虚假唤醒。

---

![图 39-1 单次事件通知的四种方案对比](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222235605127.png)

## 方案对比

| 方案 | 阻塞方式 | 问题 |
|---|---|---|
| `condition_variable` | 真阻塞 | 需要额外 mutex；notify 早于 wait 会丢通知；虚假唤醒需谓词确认 |
| `std::atomic<bool>` 标志 | **忙等（轮询）** | 占 CPU、耗电、上下文切换 |
| 条件变量 + bool 标志 | 真阻塞 | 需要 mutex；检测方既要置 flag 又要 notify，通信方式不自然 |
| `promise<void>` + `future<void>` | 真阻塞 | 共享状态堆分配；**只能通信一次** |

---

## 条件变量的三个毛病

```cpp
std::condition_variable cv;
std::mutex m;

// 检测任务
cv.notify_one();

// 反应任务
{
    std::unique_lock<std::mutex> lk(m);
    cv.wait(lk);          // 错的：可能丢通知、可能虚假唤醒
    // 处理事件
}
```

1. **多余的互斥锁**：两个任务并不共享数据，却必须用 mutex 保护条件变量
2. **通知丢失**：检测任务在反应任务 `wait` 之前就 `notify_one()`，通知丢失，反应任务永远睡下去
3. **虚假唤醒**：即使没人 notify，`wait` 也可能返回，必须在谓词里重新确认条件是否真的发生

第 3 点的正确写法：

```cpp
cv.wait(lk, [] { return eventHasOccurred(); });
```

但这要求反应任务自己能判断事件是否发生——它本来就是在等这个判断。

---

## atomic 标志：不阻塞

```cpp
std::atomic<bool> flag(false);

// 检测任务
flag = true;

// 反应任务
while (!flag) { }     // 忙等
```

没有锁、没有丢失、没有虚假唤醒，但反应线程在空转，占着硬件线程和电量。

---

## 组合方案：cv + flag

```cpp
std::condition_variable cv;
std::mutex m;
bool flag(false);                 // 有 mutex 保护，不必是 atomic

// 检测任务
{
    std::lock_guard<std::mutex> g(m);
    flag = true;
}
cv.notify_one();

// 反应任务
{
    std::unique_lock<std::mutex> lk(m);
    cv.wait(lk, [] { return flag; });
    // 处理事件
}
```

能工作，但检测任务要"先置 flag 再 notify"，反应任务要"被 notify 唤醒后再检查 flag"——绕。

---

## promise<void> + future<void>

```cpp
std::promise<void> p;

// 检测任务
p.set_value();                    // 写入 void，通知完成

// 反应任务
p.get_future().wait();            // 阻塞直到 set_value
// 处理事件
```

- 不需要 mutex
- `set_value` 早于 `wait` 也没问题（共享状态已就绪，`wait` 立即返回）
- 没有虚假唤醒
- `wait` 是**真阻塞**，不占 CPU

代价：共享状态动态分配（堆开销）；promise 只能 `set_value` 一次，通信是**一次性**的。

---

## 典型用法：先挂起线程，配置好再放行

想在启动线程后、执行任务前设置优先级/亲和性（只能通过 `native_handle` 操作）：

```cpp
std::promise<void> p;
void react();

void detect()
{
    std::thread t([] {
        p.get_future().wait();    // 挂起，等放行
        react();
    });

    // 此时 t 被挂起，可以设置优先级、亲和性
    p.set_value();                // 放行
    t.join();
}
```

如果中间抛异常，`set_value` 不会被调用，线程永远等待；用 `ThreadRAII` 析构 `join` 会卡死。这类异常安全问题需要额外处理。

---

## 通知多个反应任务：shared_future

`std::future` 只能移动，多个线程要各自持有一份可拷贝的 `std::shared_future`：

```cpp
std::promise<void> p;

void detect()
{
    auto sf = p.get_future().share();     // shared_future<void>
    std::vector<std::thread> vt;

    for (int i = 0; i < threadsToRun; ++i) {
        vt.emplace_back([sf] {            // 每个线程捕获一份副本
            sf.wait();
            react();
        });
    }

    p.set_value();                        // 所有线程同时解除挂起
    for (auto& t : vt) t.join();
}
```

---

> 现代补充：C++20 的 `std::atomic<T>` 提供了 `wait()` / `notify_one()` / `notify_all()`，可以用一个 `std::atomic<bool>` 完成类似的一次性等待而不必轮询；`std::latch` 也适合"等待一次事件"。但 `promise/future<void>` 仍是 C++11/14 里最直接的方案。

---

## 条件变量的正确模板

```cpp
std::mutex m;
std::condition_variable cv;
bool ready = false;

// 通知方
{
    std::lock_guard<std::mutex> lk(m);
    ready = true;
}
cv.notify_one();          // 锁外通知，避免等待方被唤醒后立刻阻塞

// 等待方
{
    std::unique_lock<std::mutex> lk(m);
    cv.wait(lk, [] { return ready; });   // 谓词版：处理虚假唤醒和丢失通知
}
```

即使这样写对，仍有额外 mutex 和"标志位 + 通知"两套机制；而 `promise/future` 把"一次性事件"建模成共享状态，`set_value` 之后状态永久为"就绪"，`wait` 立即返回，不需要 mutex。

---

## promise/future 的异常与一次性

```cpp
std::promise<void> p;
auto fut = p.get_future();

try {
    doWork();
    p.set_value();            // 通知成功
} catch (...) {
    p.set_exception(std::current_exception());   // 通知失败
}

// 等待方
try {
    fut.get();                // 成功返回；失败则重新抛出异常
} catch (const std::exception& e) {
    // 处理
}
```

如果 `promise` 在既没有 `set_value` 也没有 `set_exception` 的情况下销毁，共享状态里会存入 `std::future_error`（`broken_promise`），等待方 `get()` 时抛出。`set_value` 只能调用一次，第二次会抛 `future_error`（`promise_already_satisfied`）。

---

## 异常安全地放行

```cpp
void detect()
{
    std::promise<void> p;
    ThreadRAII t(std::thread([&p] {
        p.get_future().wait();
        react();
    }), ThreadRAII::DtorAction::join);

    try {
        configureThread(t.get());
        p.set_value();        // 无论中间是否抛异常都要放行
    } catch (...) {
        p.set_value();        // 至少让线程醒来退出，避免 join 卡死
        throw;
    }
}
```

更通用的做法是用一个小 RAII guard，在析构里检查是否已 `set_value`，没有就补上。

---

## C++20 的替代品

```cpp
// std::latch：一次性倒计数
std::latch ready(1);
// 等待方：ready.wait();
// 通知方：ready.count_down();

// std::atomic<bool> 的 wait/notify（C++20）
std::atomic<bool> done(false);
// 等待方：done.wait(false);       // 阻塞直到值不再为 false
// 通知方：done.store(true); done.notify_one();

// std::barrier：可重复使用的同步点
std::barrier syncPoint(threadCount);
```

| 设施 | 一次性 | 可重复 | 阻塞方式 | 标准 |
|---|---|---|---|---|
| `promise/future<void>` | 是 | 否 | 阻塞 | C++11 |
| `std::latch` | 是 | 否 | 阻塞 | C++20 |
| `std::barrier` | 否 | 是 | 阻塞 | C++20 |
| `atomic::wait` | 可复位 | 可 | 阻塞（内部 futex 等） | C++20 |
| `condition_variable` | 否 | 是 | 阻塞 | C++11 |

---

## 内存开销

`promise/future` 的共享状态通常堆分配（对象本身很小，但有一次 `new`）。对高频路径上的事件通知，如果在意这次分配，可以考虑：

- 用 `shared_future` 时只创建一次共享状态，多个等待者复用
- 性能敏感的轮询场景用 `atomic` + `wait`（C++20）
- 普通线程同步用 `condition_variable` 避免每次分配

但绝大多数场景下一次堆分配可以忽略，优先选语义最清晰的 `promise/future`。

---

## 记住

- 条件变量通信需要多余互斥锁、怕丢通知、有虚假唤醒
- 标志位方案是轮询，不是阻塞
- `promise<void>` + `future<void>` 无锁、无轮询、无虚假唤醒，但共享状态在堆上且只能通信一次
- 多个反应任务用 `shared_future`，每个线程捕获自己的副本
