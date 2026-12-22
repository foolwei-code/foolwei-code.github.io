+++
date = '2026-12-22T22:04:00+08:00'
draft = false
title = '优先考虑const_iterator而非iterator'
summary = 'Effective Modern C++ Item13'
weight = 13
+++

# 条款十三：优先考虑 const_iterator 而非 iterator

不需要修改迭代器指向的元素，就用 `const_iterator`——这是"能 const 就 const"的自然推论。C++98 里这条建议很难落实，C++11 之后才真正顺手：`cbegin/cend` 随手可得，`insert/erase` 也接受 `const_iterator`。

---

## C++98 的别扭写法

在 `vector<int>` 里找 1983 并插入 1998：

```cpp
std::vector<int>::iterator it =
    std::find(values.begin(), values.end(), 1983);
values.insert(it, 1998);
```

这里并不改元素，理应使用 `const_iterator`。C++98 的做法是强转：

```cpp
typedef std::vector<int>::iterator IterT;
typedef std::vector<int>::const_iterator ConstIterT;

ConstIterT ci =
    std::find(static_cast<ConstIterT>(values.begin()),
              static_cast<ConstIterT>(values.end()),
              1983);

values.insert(static_cast<IterT>(ci), 1998);   // 往往编译不过
```

两个障碍：

1. 非 const 容器没有直接获取 `const_iterator` 的成员函数，只能强转 `begin()/end()` 的返回值；
2. `insert/erase` 的位置参数只接受 `iterator`，而 `const_iterator` **无法转换**为 `iterator`（`static_cast`、`reinterpret_cast` 都不行）。

---

## C++11 之后

```cpp
auto it = std::find(values.cbegin(), values.cend(), 1983);
values.insert(it, 1998);      // 接受 const_iterator
```

- `cbegin()/cend()` 对非 const 容器同样可用，返回 `const_iterator`
- `insert/erase` 等接受 `const_iterator` 指定位置

---

## 泛型代码里的非成员版本

写通用容器算法时，用非成员的 `begin/end` 更通用（原生数组、只提供自由函数接口的第三方容器也能用）。C++11 提供了非成员 `begin/end`，但漏掉了非成员 `cbegin/cend`（以及 `rbegin/rend`、`crbegin/crend`）——C++14 才补齐。要在 C++11 下写通用代码，可以自己补一个：

```cpp
template <typename C>
auto cbegin(const C& container) -> decltype(std::begin(container))
{
    return std::begin(container);
}
```

原理：形参是 `const C&`，对普通容器它绑定到 `const` 版本，非成员 `begin` 返回 `const_iterator`；对原生数组，`const` 数组的元素也是 `const`，返回的指针就是 pointer-to-const，等价于 `const_iterator`。注意这里没有调用成员 `cbegin()`，只依赖 `begin()`，所以只提供 `begin()` 的容器也能用。

```cpp
template<typename C, typename V>
void findAndInsert(C& container, const V& targetVal, const V& insertVal)
{
    using std::cbegin;
    using std::cend;
    auto it = std::find(cbegin(container), cend(container), targetVal);
    container.insert(it, insertVal);
}
```

---

## auto 推不出 const_iterator

```cpp
std::vector<int> v{1, 2, 3};

auto it1 = v.begin();          // std::vector<int>::iterator
auto it2 = v.cbegin();         // std::vector<int>::const_iterator
auto it3 = std::cbegin(v);     // C++14，同样得到 const_iterator

const auto& cv = v;
auto it4 = cv.begin();         // const_iterator（调用 const 重载）
```

想只读遍历，用 `cbegin()/cend()` 或 `std::cbegin/std::cend`；用 `begin()` 再交给 `auto`，类型就是可写的 `iterator`。

## 与算法和成员函数配合

- `std::find`、`std::count`、`std::lower_bound` 等只读算法接受 `const_iterator`
- `insert`/`erase` 在 C++11 起接受 `const_iterator` 指定位置（返回的仍是 `iterator`）
- `const_iterator` 和 `iterator` 可以互相比较（`==`、`<`）
- `std::distance`、`std::advance` 对两者都适用

```cpp
std::vector<int> v{5, 1, 4};
auto cit = std::find(v.cbegin(), v.cend(), 4);
v.insert(cit, 3);              // C++11 起 OK
```

## 为什么泛型代码偏好非成员版本

成员 `cbegin()` 只有标准容器才有；原生数组、第三方容器、自定义视图不一定提供。非成员 `std::begin/std::end`（C++11）和 `std::cbegin/std::cend`（C++14）通过 ADL 找到最合适的实现，配合 `using std::begin;` 写在函数里，才能同时兼容标准容器和用户自定义类型。

```cpp
template<typename C>
void printAll(const C& c)
{
    using std::cbegin;
    using std::cend;
    for (auto it = cbegin(c); it != cend(c); ++it) { /* 只读 */ }
}
```

C++20 的 `std::ranges::cbegin` 也是同一思路，并且能处理更多 range 类型。

## 迭代器与 const 正确性

`const_iterator` 是"指向 const 元素的迭代器"：可以 `++`、可以解引用读取，但不能通过它修改元素。它和"const 的迭代器"（`const iterator`，迭代器本身不能 `++`）是两回事：

```cpp
std::vector<int> v{1, 2, 3};
std::vector<int>::const_iterator ci = v.cbegin();
*ci = 10;      // 错误：不能通过 const_iterator 修改元素
++ci;          // 可以：迭代器本身可以前进
```

优先用 `const_iterator` 让"只读访问"在类型层面表达出来，编译器就能帮你拦住意外的写入。

---

## 为什么泛型代码偏好非成员版本

```cpp
template<typename C>
void process(const C& container)
{
    auto it = std::begin(container);     // C++11
    // ...
}
```

- 成员函数 `c.begin()` / `c.cbegin()` 要求类型真的提供了这些成员；内置数组、C 风格数组没有成员
- 非成员 `std::begin(c)` / `std::end(c)` / `std::cbegin(c)` / `std::cend(c)` 同时支持标准容器、数组和自定义类型，模板里更通用
- 注意：非成员的 `std::cbegin` / `std::cend` 是 **C++14** 才加入的；C++11 里只有成员的 `cbegin()` / `cend()`，以及非成员的 `std::begin` / `std::end`

```cpp
int arr[] = {1, 2, 3};
auto it = std::cbegin(arr);      // C++14：指向 const int 的迭代器
```

---

## C++11 与 C++14/17 的细节

| 能力 | 版本 | 说明 |
|---|---|---|
| 容器成员 `cbegin()` / `cend()` | C++11 | `vector`、`list`、`map` 等都有 |
| 非成员 `std::begin` / `std::end` | C++11 | 支持数组与容器 |
| 非成员 `std::cbegin` / `std::cend` | C++14 | 泛型代码里最方便 |
| `insert` / `erase` 接受 `const_iterator` | C++11 | 之前只能用 `iterator` 调用 |
| `std::as_const` | C++17 | 把容器转成 const 引用，强制走 const 重载 |

C++11 里想让范围 for 走 const 迭代，可以这样写：

```cpp
for (const auto& x : static_cast<const std::vector<int>&>(v)) { ... }
// C++17 起：
for (const auto& x : std::as_const(v)) { ... }
```

范围 for 对非 const 容器默认调用非 const 的 `begin()`，返回 `iterator`；虽然用 `const auto&` 接收不会改元素，但拿到的是 `iterator` 而不是 `const_iterator`。

---

## 自定义容器如何支持 const_iterator

要让自己写的容器像标准容器一样工作，至少提供：

```cpp
class MyContainer {
public:
    using iterator = /* ... */;
    using const_iterator = /* ... */;

    iterator begin();
    iterator end();
    const_iterator begin() const;
    const_iterator end() const;
    const_iterator cbegin() const { return begin(); }
    const_iterator cend() const { return end(); }
};
```

同时 `iterator` 要能隐式转换成 `const_iterator`，这样 `insert(pos, ...)` 才能同时接受两种迭代器，`std::distance`、`std::find` 等算法也能无缝配合。

---

## 常见误用

```cpp
const auto it = v.begin();     // 这是 const 的 iterator：不能 ++，但能 *it = 10
*it = 10;                      // 合法！改的是元素
// ++it;                       // 错误：迭代器本身是 const

auto cit = v.cbegin();
*cit = 10;                     // 错误：元素是 const
++cit;                         // 合法
```

"const 的迭代器"和"const_iterator"只差一个词的顺序，语义完全不同；想表达只读遍历，用 `cbegin()` / `cend()` 或 `const_iterator`。

---

## 记住

- 优先使用 `const_iterator` 而非 `iterator`
- 通用代码里优先用非成员的 `begin/end/cbegin/cend`，而不是成员版本
- 非成员 `cbegin/cend` 是 C++14 才补齐的；C++11 可自行实现
