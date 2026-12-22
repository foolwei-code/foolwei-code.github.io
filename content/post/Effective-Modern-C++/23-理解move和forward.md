+++
date = '2026-12-22T22:14:00+08:00'
draft = false
title = '理解move和forward'
summary = 'Effective Modern C++ Item23'
weight = 23
+++

# 条款二十三：理解 std::move 和 std::forward

`std::move` 不移动任何东西，`std::forward` 也不转发任何东西。它们是**编译期的类型转换**，运行时不生成任何代码。记住这一点，很多"为什么没移动"的困惑就迎刃而解。

---

![图 23-1 std::move 与 std::forward 只做类型转换](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222235550495.png)

## std::move：无条件转成右值

接近标准的实现：

```cpp
template<typename T>
typename std::remove_reference<T>::type&& move(T&& param)
{
    using ReturnType = typename std::remove_reference<T>::type&&;
    return static_cast<ReturnType>(param);
}
```

- 参数是通用引用（条款 24），返回 `T` 去引用后的 `&&`，保证返回的一定是右值引用
- 唯一动作是 `static_cast`：把实参转成右值

C++14 简化为：

```cpp
template<typename T>
decltype(auto) move(T&& param)
{
    using ReturnType = std::remove_reference_t<T>&&;
    return static_cast<ReturnType>(param);
}
```

---

## 被 move 的 const 对象会被拷贝

```cpp
class Annotation {
public:
    explicit Annotation(const std::string text)
        : value(std::move(text))    // 实际调用的是拷贝构造！
    {}
private:
    std::string value;
};
```

`text` 是 `const std::string`，`std::move(text)` 得到的是 `const std::string&&`。而 `std::string` 的移动构造只接受 `std::string&&`（non-const），拷贝构造接受 `const std::string&` 并能绑定到 const 右值上——于是编译器选择拷贝。

结论：

1. **想移动就不要声明成 `const`**，否则静默退化为拷贝
2. `std::move` 不保证对象真的可移动，它只保证给你一个右值

---

## std::forward：有条件的转换

```cpp
void process(const Widget& lvalArg);   // 处理左值
void process(Widget&& rvalArg);        // 处理右值

template<typename T>
void logAndProcess(T&& param)
{
    auto now = std::chrono::system_clock::now();
    makeLogEntry("Calling 'process'", now);
    process(std::forward<T>(param));
}

Widget w;
logAndProcess(w);               // 希望调左值版本
logAndProcess(std::move(w));    // 希望调右值版本
```

`param` 本身永远是**左值**（有名字的右值引用也是左值）。如果不转发，两次调用都会命中 `process(const Widget&)`。`std::forward<T>(param)` 根据 `T` 里记录的信息决定是否转成右值：实参是左值时保持左值，实参是右值时转成右值。

---

## 两者对比

| | `std::move` | `std::forward` |
|---|---|---|
| 转换 | **无条件**转右值 | **有条件**转右值 |
| 典型用途 | 明确要"掏空"某个对象，交给移动构造/赋值 | 模板中把实参原样传给下一个函数 |
| 模板实参 | 不需要 | 需要显式给 `T` |
| 实参类型 | 任意 | 惯例要求传 non-reference 类型 |

技术上可以全部用 `std::forward` 代替 `std::move`，但没必要：

```cpp
// 用 move：简洁
Widget(Widget&& rhs) : s(std::move(rhs.s)) { ++moveCtorCalls; }

// 用 forward：啰嗦且易错
Widget(Widget&& rhs) : s(std::forward<std::string>(rhs.s)) { ++moveCtorCalls; }
```

`std::move` 表达"我要移动"的意图，`std::forward` 表达"我原样转发"的意图，语义不同，分开用。

---

## 移动之后的对象是什么状态

标准库类型被移动后处于"**有效但未指定**"（valid but unspecified）状态：

- 可以安全地析构、赋值、调用不依赖具体值的操作（如 `empty()`）
- 不要假设它为空，也不要读取它的值

```cpp
std::string a = "hello";
std::string b = std::move(a);
// a 有效，但内容未指定；可能是空串，也可能仍是 "hello"（SSO 下常见）
a.clear();          // 安全
```

自己实现移动操作时也应遵守这个约定：把源对象置为可安全析构的状态（通常把指针置空、把大小置零）。

## move_if_noexcept

标准库在"移动可能抛异常、拷贝可用"时会退回拷贝：

```cpp
std::vector<T> v;
v.push_back(std::move(x));     // 内部用 move_if_noexcept 决定移动还是拷贝
```

自己写泛型代码时也可以直接用：

```cpp
template<typename T>
void relocate(T& dst, T& src)
{
    dst = std::move_if_noexcept(src);
}
```

`std::move_if_noexcept` 在 `T` 的移动构造是 `noexcept` 或 `T` 不可拷贝时返回右值，否则返回左值。

## forward 不是万能的

`std::forward<T>(x)` 只在 `x` 是通用引用、且 `T` 是该通用引用推导出的类型时才有"转发"语义。对普通右值引用用 `std::forward` 虽然也能工作（`T` 给对的话），但语义绕；对非模板代码更没必要。

```cpp
void f(std::string&& s)
{
    g(std::forward<std::string>(s));   // 能工作，但不如 std::move(s) 清楚
    g(std::move(s));                   // 推荐
}
```

## 常见错误清单

| 写法 | 问题 |
|---|---|
| `const T&&` 形参再 `std::move` | 得到 `const T&&`，移动构造不接受，退化为拷贝 |
| `return std::move(local);` | 阻止 RVO/NRVO |
| 对通用引用用 `std::move` | 会搬空调用方传入的左值 |
| 移动后继续读源对象 | 值未指定 |
| 移动构造没标 `noexcept` | `vector` 扩容退回复制 |
| 多次使用同一个右值引用形参 | 第一次 move 后第二次拿到的是空壳 |

## 记住

- `std::move` 无条件把实参转成右值，但自身不移动任何东西
- `std::forward` 只在实参原本绑定右值时把它转成右值
- 两者在运行期什么也不做，只是 cast
- 想移动的对象不要声明为 `const`
