+++
date = '2026-12-22T22:24:00+08:00'
draft = false
title = '对auto&&形参使用decltype'
summary = 'Effective Modern C++ Item33'
weight = 33
+++

# 条款三十三：对 auto&& 形参使用 decltype 以 std::forward

泛型 lambda 的 `auto&&` 形参是通用引用，想完美转发却拿不到模板参数名 `T`——闭包类的 `operator()` 模板里才有 `T`。答案是用 `decltype(param)` 作为 `std::forward` 的模板实参。

---

## 问题

```cpp
auto f = [](auto x) { return func(normalize(x)); };
```

等价于闭包类里：

```cpp
template<typename T>
auto operator()(T x) const { return func(normalize(x)); }
```

`x` 按值传递，永远是左值。要转发，`x` 得改成 `auto&&` 并用 `std::forward`，但写什么类型？

```cpp
auto f = [](auto&& x)
         { return func(normalize(std::forward<???>(x))); };
```

lambda 里没有 `T` 这个名字可用。

---

## 用 decltype(x)

```cpp
auto f = [](auto&& param)
{
    return func(normalize(std::forward<decltype(param)>(param)));
};
```

为什么可行：

- 传**左值**：`param` 类型是 `T&`，`decltype(param)` 是 `T&`——正是 `std::forward` 惯例要求的左值引用类型
- 传**右值**：`param` 类型是 `T&&`，`decltype(param)` 是 `T&&`（右值引用）

右值的情况传的是 `T&&` 而不是惯例的非引用 `T`，但 `std::forward<T&&>` 实例化后：

```cpp
Widget&& && forward(Widget& param)      // 折叠前
Widget&& forward(Widget& param)         // 折叠后，与 forward<Widget> 完全相同
```

引用折叠让 `T&&` 和 `T` 得到同样的结果，所以左值右值都正确。

---

## 可变参数版

```cpp
auto f = [](auto&&... params)
{
    return func(normalize(std::forward<decltype(params)>(params)...));
};
```

每个 `params` 各自 `decltype` 后转发，泛型 lambda 也能完美转发任意数量实参。

> C++20 支持模板形参的 lambda，可以直接写 `[]<typename T>(T&& x) { ... std::forward<T>(x) ... }`，就不需要 `decltype` 技巧了。

---

## 为什么是 decltype(param) 而不是别的

`param` 的声明类型就是 `auto&&` 推导后的结果：

```cpp
auto f = [](auto&& param) { /* ... */ };
// 大致等价于：
struct Closure {
    template<typename T>
    auto operator()(T&& param) const { /* ... */ }
};
```

- 传左值 `Widget&`：`T = Widget&`，`param` 的声明类型 `T&&` 折叠为 `Widget&`，`decltype(param)` 是 `Widget&`
- 传右值 `Widget`：`T = Widget`，`param` 是 `Widget&&`，`decltype(param)` 是 `Widget&&`

`std::forward<T>` 的惯例是左值传 `T&`、右值传非引用 `T`，而这里右值拿到的是 `Widget&&`；不过 `forward<Widget&&>` 经引用折叠与 `forward<Widget>` 完全等价，所以结果一样正确。

---

## 常见错误：按值 auto 形参

```cpp
auto bad = [](auto x) {
    return sink(std::forward<decltype(x)>(x));   // 永远按右值转发！
};
```

`x` 是局部变量，声明类型是 `T`（非引用），`decltype(x)` 是 `T`，于是 `std::forward<T>(x)` 把 `x` 转成右值——即使调用方传的是左值，也会被移动。按值形参本身已经拷贝了一份，再 move 通常无害，但会让人误以为在完美转发；真正需要转发必须写 `auto&&`。

---

## 返回转发结果

```cpp
auto f = [](auto&& x) -> decltype(auto) {
    return std::forward<decltype(x)>(x);
};
```

返回类型用 `decltype(auto)` 才能保留引用类别：如果写 `auto`，返回值会退化，左值变成副本、右值被移动。这个模式常用于写通用访问器或 `std::apply` 风格的辅助函数。

---

## 可变参数与 apply 风格

```cpp
auto invoke = [](auto&& func, auto&&... args) -> decltype(auto) {
    return std::forward<decltype(func)>(func)(
        std::forward<decltype(args)>(args)...);
};
```

对每个参数分别 `decltype` 后展开，和 `std::apply` 的内部写法同构；`decltype(auto)` 返回保证返回值类别不丢失。

---

## C++20 模板 lambda

```cpp
auto f = []<typename T>(T&& param) {
    return func(normalize(std::forward<T>(param)));
};
```

有了显式模板形参 `T`，就能直接写 `std::forward<T>`，不需要 `decltype` 技巧；参数包同理：`[]<typename... Ts>(Ts&&... params) { ... }`。C++20 还支持显式指定模板实参调用，例如 `f.operator()<int>(...)`。

---

## 何时还需要 decltype 技巧

- 代码要兼容 C++14/17（模板 lambda 是 C++20）
- 闭包作为普通泛型 lambda 传递，不需要暴露模板形参名
- 变参泛型 lambda 中每个参数独立推导，`decltype` 更直接

---

## 一个完整的通用包装器

把"转发一次调用"封装成可复用的 lambda：

```cpp
auto makeCallable = [](auto&& func)
{
    return [f = std::forward<decltype(func)>(func)](auto&&... args) mutable -> decltype(auto)
    {
        return std::forward<decltype(f)>(f)(
            std::forward<decltype(args)>(args)...);
    };
};
```

- 外层 `auto&& func` 是通用引用，`std::forward<decltype(func)>(func)` 把可调用对象按原值类别捕获进内层闭包
- 内层 `auto&&... args` 是通用引用参数包，逐个 `decltype` 后转发
- `mutable` 让 `operator()` 可以调用非 const 的可调用对象
- `-> decltype(auto)` 保留返回值类别（引用或值）

---

## decltype(param) 与 decltype((param)) 的区别

```cpp
auto f = [](auto&& param) {
    using A = decltype(param);     // 声明类型：左值时 T&，右值时 T&&
    using B = decltype((param));   // 加括号是左值表达式：永远是 T&
};
```

`param` 是未加括号的 id-expression，`decltype(param)` 给出它的**声明类型**；写成 `decltype((param))` 得到的是"表达式 `param` 的类型"，因为 `param` 作为表达式永远是左值，结果永远是左值引用。转发时必须用不带括号的 `decltype(param)`，否则右值实参会被当成左值转发。

---

## 常见编译错误与排查

1. **`std::forward` 报 "no matching function"**：检查 `decltype` 里是不是多写了括号，或形参是不是按值的 `auto x`
2. **左值实参被移动**：检查是否写成按值 `auto x` + `std::forward<decltype(x)>(x)`，按值形参永远是右值转发
3. **返回值悬空**：返回 `decltype(auto)` 时如果返回的是函数内局部变量的引用，注意生命周期；返回 `std::forward` 的结果通常没问题，因为引用指向调用方实参
4. **C++14 下不能用模板 lambda**：改用 `decltype` 技巧；C++20 起可以写 `[]<typename T>(T&& x)`

---

## 记住

- 泛型 lambda 的 `auto&&` 形参是通用引用
- 用 `std::forward<decltype(param)>(param)` 转发；左值得到 `T&`，右值得到 `T&&`，引用折叠保证两者都正确
- 可变参数版本对每个 `params` 做 `decltype` 并展开
