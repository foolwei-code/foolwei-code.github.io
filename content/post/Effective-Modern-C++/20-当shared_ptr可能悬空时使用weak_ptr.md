+++
date = '2026-12-22T22:11:00+08:00'
draft = false
title = '当shared_ptr可能悬空时使用weak_ptr'
summary = 'Effective Modern C++ Item20'
weight = 20
+++

# 条款二十：当 shared_ptr 可能悬空时使用 weak_ptr

`std::weak_ptr` 是 `shared_ptr` 的"观察者"：它指向同一个对象、共享同一个控制块，但**不增加强引用计数**，因此不会延长对象寿命。它不能解引用，也不能判空——用之前必须先 `lock()` 拿到一个 `shared_ptr`。

---

## 基本用法

```cpp
auto spw = std::make_shared<Widget>();   // 强引用计数 = 1
std::weak_ptr<Widget> wpw(spw);          // 强引用计数仍为 1

spw = nullptr;                           // 对象析构，计数 = 0，wpw 悬空（expired）
```

不能直接 `*wpw` 或 `wpw->`。正确的访问方式是原子地"检查并提升"：

```cpp
if (wpw.expired()) { /* 已悬空 */ }      // 仅检查，单独用有竞态

std::shared_ptr<Widget> spw1 = wpw.lock();   // 过期则返回空 shared_ptr
std::shared_ptr<Widget> spw2(wpw);           // 过期则抛 std::bad_weak_ptr
```

`lock()` 把"检查 + 解引用"合成一个原子步骤，多线程下也不会在两步之间被析构。

---

## 三个典型场景

### 1. 缓存

工厂函数 `loadWidget(id)` 很贵，想缓存结果。缓存不能拥有对象（否则永不释放），又必须知道对象是否已被调用方销毁——用 `weak_ptr`：

```cpp
std::shared_ptr<const Widget> fastLoadWidget(WidgetID id)
{
    static std::unordered_map<WidgetID, std::weak_ptr<const Widget>> cache;

    auto objPtr = cache[id].lock();       // 提升为 shared_ptr，或为空
    if (!objPtr) {
        objPtr = loadWidget(id);          // 未命中：加载
        cache[id] = objPtr;               // 只存弱引用
    }
    return objPtr;
}
```

缓存返回 `shared_ptr` 而不是 `unique_ptr`，因为只有 `shared_ptr` 管理的对象才能被 `weak_ptr` 安全观察。

### 2. 观察者模式

Subject 持有 `weak_ptr<Observer>` 列表：通知前 `lock()`，观察者已销毁就跳过。Subject 不控制观察者寿命，也不会访问悬空指针。

### 3. 打破循环引用

```
A ──shared_ptr──> B
A <──shared_ptr── B     // 环：引用计数永远 >= 1，两个对象都泄漏
```

把其中一个方向改成 `weak_ptr` 即可：`B` 观察 `A`，但不拥有 `A`。

| 从 B 指向 A 的指针 | 问题 |
|---|---|
| 裸指针 | A 销毁后 B 不知道，解引用未定义行为 |
| `shared_ptr` | A、B 互相持有，循环引用泄漏 |
| `weak_ptr` | 不影响 A 的计数，B 能检测悬空——正确 |

树形结构（子只被父拥有）则不需要 `weak_ptr`：父→子用 `unique_ptr`，子→父用裸指针（子的寿命一定短于父）。

---

## 开销

`weak_ptr` 和 `shared_ptr` 大小相同、共用控制块。它不影响**强引用计数**（对象寿命），但会操作控制块里的**第二个计数**：weak count。只要还有 `weak_ptr` 指向控制块，控制块就不能释放——这也是条款 21 里 `make_shared` 可能延迟释放大对象内存的原因。

---

## lock() 才是正确的访问入口

```cpp
std::weak_ptr<Widget> wp;
if (auto sp = wp.lock()) {      // 原子地检查并提升
    sp->doSomething();          // 对象保证存活
} else {
    // 对象已销毁
}
```

不要写 `if (!wp.expired()) { wp.lock()->... }`：`expired()` 返回 false 之后、`lock()` 之前，另一个线程可能释放了最后一个 `shared_ptr`。`lock()` 是唯一原子安全的"检查并使用"操作。

## 缓存里过期条目怎么办

`fastLoadWidget` 只负责命中/未命中，过期的 `weak_ptr` 会一直留在 `unordered_map` 里。工程上通常定期清理：

```cpp
void purgeExpired()
{
    for (auto it = cache.begin(); it != cache.end(); ) {
        if (it->second.expired()) it = cache.erase(it);
        else ++it;
    }
}
```

缓存条目数不大时也可以只在插入时顺手清理几个。用 `weak_ptr` 做缓存的前提是：**缓存不决定对象寿命**，调用方用完自动销毁，缓存只做"还在就复用"。

## 观察者模式示例

```cpp
class Subject {
public:
    void addObserver(const std::shared_ptr<Observer>& o) { observers_.push_back(o); }

    void notify()
    {
        for (auto it = observers_.begin(); it != observers_.end(); ) {
            if (auto o = it->lock()) {
                o->onNotify();
                ++it;
            } else {
                it = observers_.erase(it);    // 观察者已销毁，顺手移除
            }
        }
    }
private:
    std::vector<std::weak_ptr<Observer>> observers_;
};
```

Subject 不拥有 Observer；Observer 销毁后，`lock()` 返回空，自动跳过。

## weak_ptr 的计数与生命周期

- 强引用计数为 0 时，**对象析构**（调用删除器）
- 弱引用计数为 0 时，**控制块释放**
- 所以对象销毁后控制块可能还在（还有 `weak_ptr` 活着），`weak_ptr` 仍能安全地 `expired()` 返回 true
- `weak_ptr` 大小与 `shared_ptr` 相同，构造/析构/赋值也涉及原子操作（操作的是弱计数）

## 其他接口

| 操作 | 作用 |
|---|---|
| `lock()` | 返回 `shared_ptr`，过期则为空 |
| `expired()` | 等价于 `use_count() == 0`，单独用有竞态 |
| `use_count()` | 调试用，多线程下只作近似 |
| `reset()` | 放弃观察 |
| `owner_before()` | 比较控制块地址，可用于 `std::set` 排序 |

C++17 的 `std::weak_from_this()` 让 `enable_shared_from_this` 的类可以直接拿到 `weak_ptr`，适合在对象内部保存对自身的弱引用。

## 记住

- 用 `std::weak_ptr` 替代可能悬空的 `std::shared_ptr`
- 访问前用 `lock()` 提升为 `shared_ptr`；`expired()` 单独检查有竞态
- 典型场景：缓存、观察者列表、打破 `shared_ptr` 循环引用
