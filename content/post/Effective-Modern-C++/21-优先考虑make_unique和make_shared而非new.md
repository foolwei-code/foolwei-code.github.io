+++
date = '2026-12-22T22:12:00+08:00'
draft = false
title = '优先考虑make_unique和make_shared而非new'
summary = 'Effective Modern C++ Item21'
weight = 21
+++

# 条款二十一：优先考虑 make_unique 和 make_shared，而非直接使用 new

`make` 函数三个好处：**不重复类型**、**异常安全**、**少一次内存分配**。但它也有覆盖不到的场景：自定义删除器、花括号初始化、重载了 `operator new` 的类、以及大对象配 `weak_ptr` 时的内存滞留。

---

![图 21-1 shared_ptr(new Widget) 两次分配 vs make_shared 一次分配](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222235543039.png)

## 先补上 make_unique

`std::make_shared` 是 C++11 的，`std::make_unique` 到 C++14 才进标准。C++11 可以自己写一个基础版：

```cpp
template<typename T, typename... Ts>
std::unique_ptr<T> make_unique(Ts&&... params)
{
    return std::unique_ptr<T>(new T(std::forward<Ts>(params)...));
}
```

这个简易版不支持数组（标准库的 `std::make_unique` 在 C++14 有 `T[]` 重载），也不支持自定义删除器。自己写时**不要放进 `std` 命名空间**，否则升级标准库会冲突。

第三个 `make` 函数是 `std::allocate_shared`，行为和 `make_shared` 一样，只是第一参数是分配器。

---

## 理由一：不重复类型

```cpp
auto upw1 = std::make_unique<Widget>();
std::unique_ptr<Widget> upw2(new Widget);    // Widget 写了两遍

auto spw1 = std::make_shared<Widget>();
std::shared_ptr<Widget> spw2(new Widget);    // 同样重复
```

---

## 理由二：异常安全

```cpp
void processWidget(std::shared_ptr<Widget> spw, int priority);
int computePriority();

processWidget(std::shared_ptr<Widget>(new Widget), computePriority());   // 可能泄漏！
```

实参求值顺序未指定。编译器可以生成这样的顺序：

1. `new Widget`
2. `computePriority()` —— 若此时抛异常
3. `std::shared_ptr` 构造函数

第 2 步抛异常时，第 1 步分配的 `Widget` 还没交给 `shared_ptr`，直接泄漏。换成 `make_shared` 就没有这个问题：`make_shared` 的调用是一个整体，要么已完成（对象已在 `shared_ptr` 手中），要么还没开始。

```cpp
processWidget(std::make_shared<Widget>(), computePriority());   // 安全
```

`make_unique` 同理。

---

## 理由三：少一次分配

```cpp
std::shared_ptr<Widget> spw(new Widget);     // 两次分配：Widget + 控制块
auto spw = std::make_shared<Widget>();       // 一次分配：对象和控制块放一起
```

代码更小、更快，控制块里的簿记信息也更少。

---

## 什么时候不能用 make

### 1. 需要自定义删除器

```cpp
auto widgetDeleter = [](Widget* pw) { /* ... */ };

std::unique_ptr<Widget, decltype(widgetDeleter)>
    upw(new Widget, widgetDeleter);

std::shared_ptr<Widget> spw(new Widget, widgetDeleter);
```

`make` 函数没有接收删除器的重载。

### 2. 需要花括号初始化

`make` 函数内部用**圆括号**完美转发：

```cpp
auto upv = std::make_unique<std::vector<int>>(10, 20);   // 10 个元素，值为 20
```

想得到 `{10, 20}` 两个元素，只能：

```cpp
auto initList = { 10, 20 };                                // initializer_list<int>
auto spv = std::make_shared<std::vector<int>>(initList);   // 转发整个 initList
```

花括号实参本身无法完美转发（条款 30）。

### 3. 类重载了 operator new / operator delete

`make_shared` 把对象和控制块合并分配，请求的内存大小不等于 `sizeof(Widget)`；而重载了 `operator new` 的类通常只处理精确大小的内存块。这类类型直接用 `new` 再交给 `shared_ptr`。

### 4. 大对象 + weak_ptr 长期存活

`make_shared` 把对象和控制块放在同一块内存里，只要还有 `weak_ptr` 活着（weak count > 0），控制块不能释放，**整块内存（包括大对象占的空间）都不能释放**。若对象很大、且最后一个 `shared_ptr` 销毁后 `weak_ptr` 还会活很久，用 `new` 让对象内存及时归还更好。

---

## 必须用 new 时：保证异常安全

把 `new` 和 `shared_ptr` 构造放进**同一条不做其他事的语句**里：

```cpp
std::shared_ptr<Widget> spw(new Widget, cusDel);   // 安全
processWidget(spw, computePriority());
```

若想避免传左值导致的引用计数原子递增，再 `std::move`：

```cpp
processWidget(std::move(spw), computePriority());  // 安全且不拷贝
```

---

## make_shared 与 make_unique 对照

| 特性 | `std::make_unique` | `std::make_shared` |
|---|---|---|
| 引入标准 | C++14（C++11 可手写） | C++11 |
| 分配次数 | 1 次（对象） | 1 次（对象 + 控制块合并） |
| 自定义删除器 | 不支持，需 `new` + `unique_ptr` 构造 | 不支持，需 `new` + `shared_ptr` 构造 |
| 花括号初始化 | 不支持，需先造 `initializer_list` | 不支持，同样需先造 |
| 数组支持 | C++14 起有 `make_unique<T[]>` | C++20 起有 `make_shared<T[]>` |
| 控制块/内存滞留 | 不涉及 | 有 `weak_ptr` 时整块内存延迟释放 |

`allocate_shared` 是 `make_shared` 的分配器版本：

```cpp
std::allocator<Widget> alloc;
auto sp = std::allocate_shared<Widget>(alloc, 42);
```

对象和控制块仍然一次分配，只是使用你提供的分配器；同样不支持自定义删除器。

## 异常安全到底防住了什么

```cpp
processWidget(std::shared_ptr<Widget>(new Widget), computePriority());
```

C++17 之前函数实参的求值顺序是未指定的，编译器可以先生成 `new Widget`，再算 `computePriority()`，最后才调用 `shared_ptr` 构造。如果 `computePriority()` 抛异常，裸指针丢失。`make_shared` 把"分配 + 构造 + 交给智能指针"合成一个调用，不存在这个缝隙。

C++17 起函数实参求值顺序有了更多规定（但仍不是完全从左到右），不要依赖它来修复这种代码——用 `make` 函数才是正解。

## 大对象 + weak_ptr 的滞留

```cpp
class Big { char data[1 << 20]; };

auto sp = std::make_shared<Big>();
std::weak_ptr<Big> wp = sp;
sp.reset();                 // Big 析构，但 1MB 内存还没还给系统
// wp 还活着，控制块和对象共用同一块内存
wp.reset();                 // 这时整块内存才释放
```

如果对象很大、且 `weak_ptr` 会长期存在（比如缓存），用 `new` 单独分配对象、让控制块独立，`shared_ptr` 归零时大对象内存立刻释放。

## 自定义 operator new 的类

```cpp
class Widget {
public:
    void* operator new(std::size_t sz);   // 只处理 sizeof(Widget)
    void operator delete(void* p);
};
```

`make_shared` 一次分配的大小是 `sizeof(Widget) + 控制块`，与重载的 `operator new` 预期不符；这种类型应直接 `new Widget` 再交给 `shared_ptr`。

## 记住

- 相比直接 `new`，`make` 函数消除重复代码、提高异常安全；`make_shared` 还少一次分配
- 不能用 `make` 的场景：自定义删除器、花括号初始化
- `shared_ptr` 还要额外注意：重载 `operator new` 的类；大对象且 `weak_ptr` 比 `shared_ptr` 活得更久
