+++
date = '2026-12-22T22:02:00+08:00'
draft = false
title = '优先考虑使用deleted函数而非未定义的私有声明'
summary = 'Effective Modern C++ Item11'
weight = 11
+++

# 条款十一：优先考虑使用 deleted 函数而非未定义的私有声明

想禁用一个函数，C++98 的套路是"声明为 `private` 且不定义"；C++11 直接用 `= delete`。后者不仅写法直白，还把错误从链接期提前到了编译期，并且能删任何函数——不只是成员函数。

---

## 从 private 未定义到 = delete

标准库的 `basic_ios` 不允许拷贝，C++98 里是这样做的：

```cpp
template <class charT, class traits = char_traits<charT>>
class basic_ios : public ios_base {
private:
    basic_ios(const basic_ios&);            // 只声明，不定义
    basic_ios& operator=(const basic_ios&);
};
```

外部调用会因访问权限被挡；类内成员或友元误用则要等到**链接期**才报"缺少定义"。C++11 改成：

```cpp
template <class charT, class traits = char_traits<charT>>
class basic_ios : public ios_base {
public:
    basic_ios(const basic_ios&) = delete;
    basic_ios& operator=(const basic_ios&) = delete;
};
```

三点实质区别：

1. **编译期报错**：任何调用（包括成员函数、友元内部）直接编译失败，不再拖到链接。
2. **习惯上写成 public**：编译器先检查访问性再看是否 deleted；写成 private 时有些编译器只报"private"，掩盖了真正原因。
3. **能删任何函数**：只有成员函数才能是 private，但普通函数、模板特化都可以 `= delete`。

---

## 用 deleted 重载拦截无意义的隐式转换

```cpp
bool isLucky(int number);        // 原版
bool isLucky(char) = delete;     // 拒绝 char
bool isLucky(bool) = delete;     // 拒绝 bool
bool isLucky(double) = delete;   // 拒绝 float 和 double

if (isLucky('a'))  { /* 错误：调用 deleted 重载 */ }
if (isLucky(true)) { /* 错误 */ }
if (isLucky(3.5f)) { /* 错误 */ }
```

`float` 被 `double` 重载拦下，是因为 `float→double` 优于 `float→int`。虽然 deleted 函数不能被调用，它仍参与重载决议——这正是它能拦截调用的原因。

---

## 禁用模板的特定实例化

```cpp
template<typename T>
void processPointer(T* ptr);
```

假设这个模板只该接受普通对象指针，`void*` 不能解引用、`char*` 通常代表 C 风格字符串，都应拒绝：

```cpp
template<>
void processPointer<void>(void*) = delete;

template<>
void processPointer<char>(char*) = delete;
```

`const void*`、`const char*` 以及其他字符类型（`wchar_t`、`char16_t`、`char32_t`）按同样方式补上特化删除。

如果 `processPointer` 是类 `Widget` 的成员模板，C++98 的 private 方案行不通——模板特化必须写在类外（命名空间作用域），而类外的特化不能有不同于主模板的访问级别：

```cpp
class Widget {
public:
    template<typename T>
    void processPointer(T* ptr) { /* ... */ }
};

template<>
void Widget::processPointer<void>(void*) = delete;   // 仍然是 public，但已删除
```

deleted 函数没有访问级别问题，正好可以在类外删除。

---

## = delete 与 = default 的分工

- `= default`：只能用于**特殊成员函数**（默认构造、析构、拷贝/移动构造与赋值），表示"用编译器生成的版本"
- `= delete`：可以用于**任何函数**，表示"这个函数存在但不可调用"

```cpp
struct NonCopyable {
    NonCopyable() = default;
    NonCopyable(const NonCopyable&) = delete;
    NonCopyable& operator=(const NonCopyable&) = delete;

    NonCopyable(NonCopyable&&) = default;              // 只可移动
    NonCopyable& operator=(NonCopyable&&) = default;
};
```

注意：**删除了移动构造后，右值构造不会回退到拷贝构造**。deleted 函数仍参与重载决议，右值会优先匹配到被删除的移动构造，直接编译失败——这正是我们想要的效果；如果希望右值也能构造，就别删移动，或者把拷贝保留。

## 删除特殊函数的影响

- 删除析构函数：对象无法正常销毁（栈对象离开作用域报错），极少使用
- 删除拷贝、保留移动：得到只可移动类型（`unique_ptr`、`thread`、`future` 都是这个套路）
- 删除 `operator new`：禁止堆分配：

```cpp
struct StackOnly {
    void* operator new(std::size_t) = delete;
    void operator delete(void*) = delete;
};
```

## 类型特征能检测到 delete

标准库的 `std::is_copy_constructible<T>`、`std::is_move_constructible<T>` 会检查表达式是否真的可构造，deleted 函数会让结果为 `false`。所以"删掉拷贝构造"不仅是文档约定，还能被 `static_assert`、`if constexpr`、SFINAE 感知。

## 常见使用清单

| 目的 | 写法 |
|---|---|
| 禁止拷贝 | 拷贝构造、拷贝赋值 `= delete` |
| 只可移动 | 拷贝 `= delete`，移动 `= default` |
| 禁止某种隐式转换 | 对应重载 `= delete`（如 `f(char)`） |
| 禁止模板实例化 | 显式特化 `= delete`（如 `processPointer<void>`） |
| 禁止堆分配 | `operator new` `= delete` |

## 记住

- 相比"声明为 private 且不定义"，优先用 `= delete`
- 任何函数都能被删除，包括非成员函数和模板特化
- deleted 函数仍参与重载决议，因此能用来拦截不想要的隐式转换
- deleted 函数通常是 public 的，这样报错信息更直接
