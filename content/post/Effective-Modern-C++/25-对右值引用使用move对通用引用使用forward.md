+++
date = '2026-12-22T22:16:00+08:00'
draft = false
title = '对右值引用使用move对通用引用使用forward'
summary = 'Effective Modern C++ Item25'
weight = 25
+++

# 条款二十五：对右值引用使用 std::move，对通用引用使用 std::forward

规则一句话：**右值引用一定绑定右值，用 `std::move`；通用引用有时绑定右值，用 `std::forward`**。反过来用（尤其对通用引用用 `std::move`）会把调用方的左值悄悄搬空。

---

## 为什么不能混用

```cpp
class Widget {
public:
    template<typename T>
    void setName(T&& newName)                 // 通用引用
    { name = std::move(newName); }            // 错误！
private:
    std::string name;
};

std::string getWidgetName();
auto n = getWidgetName();
Widget w;
w.setName(n);            // n 是左值，却被移动进 w.name —— 调用后 n 的值未知
```

调用方以为 `setName(n)` 只是读一下 `n`，结果 `n` 被搬空。如果换成 `std::forward<T>(newName)`，传左值就拷贝，传右值才移动。

---

## 为什么不用"const 左值引用 + 右值引用"两个重载

```cpp
void setName(const std::string& newName) { name = newName; }
void setName(std::string&& newName)      { name = std::move(newName); }
```

能工作，但：

1. **参数一多就爆炸**：n 个参数要 2ⁿ 个重载
2. **可变参数没法写**：`make_shared`、`make_unique` 只能靠通用引用
3. **性能反而可能变差**：`w.setName("Adela Novak")` 时，通用引用版本能把字面量直接传给 `std::string` 赋值；重载版本要先构造一个临时 `std::string`，再移动

所以模板函数用通用引用 + `std::forward` 是正解。

---

## 同一对象多次使用时，最后一次才 move/forward

```cpp
template<typename T>
void setSignText(T&& text)
{
    sign.setText(text);                        // 先用，不改 text

    auto now = std::chrono::system_clock::now();
    signHistory.add(now, std::forward<T>(text));   // 最后一次，转发
}
```

`std::forward` 放在最后一次使用处，前面的调用仍能读到 `text`。

---

## 返回值的两种情况

### 返回右值引用 / 通用引用形参：要 move/forward

```cpp
Matrix operator+(Matrix&& lhs, const Matrix& rhs)
{
    lhs += rhs;
    return std::move(lhs);        // 移入返回值
}

template<typename T>
Fraction reduceAndCopy(T&& frac)
{
    frac.reduce();
    return std::forward<T>(frac); // 右值移动，左值拷贝
}
```

省略 `std::move`，`lhs` 作为左值会被拷贝。即便类型暂时不支持移动，转成右值也只是退回拷贝，不会更差。

### 返回局部对象：**不要** move

```cpp
Widget makeWidget()
{
    Widget w;
    // ...
    return w;                     // 正确：RVO 或隐式移动
    // return std::move(w);       // 错误：阻止 RVO
}
```

`return w;` 满足返回值优化（RVO）条件：编译器可以直接在返回值内存中构造 `w`，零拷贝零移动。即使不做 RVO，标准也规定把 `w` 当作右值处理（隐式移动）。

写 `return std::move(w);` 后，返回的是 `w` 的引用而不是局部对象，**不满足 RVO 条件**，编译器只能老老实实移动一次。本想优化，反而堵死了优化。

按值传参的形参返回同理：`Widget makeWidget(Widget w) { return w; }` 编译器会当作 `return std::move(w);`。

---

## 右值引用形参本身是左值

```cpp
void f(Widget&& w)
{
    g(w);                 // 调用 g(Widget&)，不是 g(Widget&&)！
    g(std::move(w));      // 才是右值
}
```

"右值引用"说的是它**绑定的对象**是右值，不是这个形参表达式本身。形参是有名字的变量，所以是左值。这也是为什么转发时要 `std::move` / `std::forward`。

## 成员初始化列表里的 move

```cpp
class Widget {
public:
    Widget(std::string s) : name(std::move(s)) {}   // 按值接收 + move 进成员
private:
    std::string name;
};
```

如果构造函数形参是 `const std::string&`，这里就只能拷贝；按值接收再 `std::move`（条款 41）能同时覆盖左值和右值。

## 返回值的两种情况再强调一次

```cpp
Widget makeWidget()
{
    Widget w;
    return w;                // RVO 或隐式 move
    // return std::move(w);  // 错：阻止 RVO
}

Widget makeWidget(Widget w)
{
    return w;                // 形参返回：编译器当作 return std::move(w)
}
```

形参不参与 RVO，但标准允许/要求把它当右值返回；局部对象满足 RVO 条件时优先 RVO。只有返回**右值引用形参**或**通用引用形参**时，才需要显式 `std::move` / `std::forward`。

## 什么时候用 move_if_noexcept

自己写容器、重新分配缓冲区的代码时：

```cpp
template<typename T>
void reallocate(T* oldBuf, std::size_t n)
{
    T* newBuf = static_cast<T*>(::operator new(n * sizeof(T)));
    for (std::size_t i = 0; i < n; ++i) {
        new (newBuf + i) T(std::move_if_noexcept(oldBuf[i]));
    }
    // 析构旧元素、释放旧内存...
}
```

移动构造不是 `noexcept` 且类型可拷贝时，`move_if_noexcept` 返回左值，走拷贝，保证强异常安全。

## 转发与 decltype

泛型 lambda 或宏里拿不到 `T` 时，用 `decltype(param)`：

```cpp
auto f = [](auto&& x) { g(std::forward<decltype(x)>(x)); };
```

左值时 `decltype(x)` 是 `U&`，右值时是 `U&&`，配合引用折叠都能正确转发（条款 33）。

## 记住

- 右值引用用 `std::move`，通用引用用 `std::forward`
- 通用引用上绝不能 `std::move`，否则会偷走调用方的左值
- 同一对象多次使用时，只在最后一次 move/forward
- 返回右值引用/通用引用形参要 move/forward；返回局部对象绝不要 move
