+++
date = '2026-12-22T22:05:00+08:00'
draft = false
title = '如果函数不抛出异常请使用noexcept'
summary = 'Effective Modern C++ Item14'
weight = 14
+++

# 条款十四：如果函数不抛出异常，请使用 noexcept

`noexcept` 不只是文档性的承诺，它是**函数接口的一部分**：调用方会据此决定走移动还是拷贝、要不要保证栈可展开。用对了能换来实打实的优化，用错了（把异常中立函数标成 `noexcept`）则直接 `std::terminate`。

---

## 从 throw() 到 noexcept

```cpp
int f(int x) throw();    // C++98 风格，已废弃
int f(int x) noexcept;   // C++11 风格
```

运行时行为的关键差别：C++98 的 `throw()` 抛异常时**一定**先展开调用栈到调用者再终止；`noexcept` 只**可能**展开栈，编译器因此可以不为栈展开做额外准备。优化器可生成的代码量：

```cpp
RetType f(params) noexcept;   // 优化最激进
RetType f(params) throw();    // 优化较少
RetType f(params);            // 优化较少
```

---

## 最典型的受益者：移动与 swap

`std::vector` 扩容时要把旧元素搬到新内存。C++98 只有拷贝，中途抛异常时旧元素还在，`push_back` 能提供强异常安全保证；C++11 想换成移动，但若移动第 n+1 个元素时抛异常，前 n 个已经被搬走，原容器回不去了。

所以标准库策略是"**能移动就移动，否则拷贝**"：`push_back` 内部用 `std::move_if_noexcept`，它检查类型的移动构造是否 `noexcept`（通过 `std::is_nothrow_move_constructible`）。

```cpp
struct Widget {
    Widget(Widget&&) noexcept;          // 加 noexcept，vector 才敢用移动
    Widget(const Widget&);
};
```

`swap` 同理，而且会层层传染：`std::pair` 的 `swap`、数组的 `swap` 都是**条件 noexcept**：

```cpp
template <class T, size_t N>
void swap(T (&a)[N], T (&b)[N]) noexcept(noexcept(swap(*a, *b)));

template <class T1, class T2>
struct pair {
    void swap(pair& p) noexcept(noexcept(swap(first, p.first)) &&
                                noexcept(swap(second, p.second)));
};
```

底层类型的 `swap` 不 `noexcept`，上层所有复合结构的 `swap` 就都不 `noexcept`。所以自定义类型的移动操作和 `swap` 只要做得到，就该标 `noexcept`。

---

## 哪些函数默认就是 noexcept

- 内存释放函数（`operator delete`、`operator delete[]`）
- 析构函数（用户定义的和编译器生成的）

除非类成员显式声明了 `noexcept(false)` 的析构函数。标准库容器若使用了一个可能抛异常的析构函数，行为是未定义的。

---

## 别乱标：异常中立函数不是 noexcept

**异常中立（exception-neutral）**函数自己不处理异常，但允许内部调用抛出的异常继续往上传播。它不保证不抛，因此绝不能标 `noexcept`——否则异常一旦冒出就 `std::terminate`。大多数函数都是异常中立的。

另一个边界是**契约**：

- 宽泛契约（无前置条件）：可以放心标 `noexcept`
- 严格契约（有前置条件）：要谨慎。实现里若想检查前置条件并抛异常报告违规，`noexcept` 会让程序直接终止，测试也不好做

也不该为了标 `noexcept` 去扭曲实现——比如把内部可能抛的异常全 catch 掉换成状态码，调用方反而更麻烦。

---

## 接口承诺不可收回

```cpp
void setup();     // 文档说不会抛，但没有 noexcept（可能是 C 库）
void cleanup();

void doWork() noexcept
{
    setup();
    cleanup();
}
```

这段代码合法：`noexcept` 函数可以调用非 `noexcept` 函数，只是后果自负。但如果将来 `doWork` 内部真抛了异常，调用方依赖的 `noexcept` 不会给你留退路。加 `noexcept` 前要确认它在可见的未来都不抛。

---

## noexcept 运算符：查询与条件声明

`noexcept(expr)` 是一个编译期布尔值，判断 `expr` 是否声明为不抛异常，不会真的执行它：

```cpp
static_assert(noexcept(std::vector<int>{}));            // 默认构造不抛
static_assert(!noexcept(std::vector<int>().at(0)));     // at 可能抛 out_of_range
```

由此可以写**条件 noexcept**：一个函数的异常说明取决于它调用的操作是否 `noexcept`：

```cpp
template<typename T>
void swap(T& a, T& b) noexcept(noexcept(a.swap(b)))
{
    a.swap(b);
}
```

标准库的 `std::pair::swap`、数组 `swap` 都这么写，底层类型的 `swap` 是否 `noexcept` 会逐层向上传递。

## move_if_noexcept 怎么选

`std::vector` 扩容时用 `std::move_if_noexcept`：

```cpp
struct Bad {
    Bad(Bad&&);                 // 没标 noexcept
    Bad(const Bad&);
};

static_assert(std::is_nothrow_move_constructible<Bad>::value == false);
```

此时 `vector<Bad>` 扩容会退回拷贝，因为移动可能抛异常会破坏强异常安全保证。给移动构造加上 `noexcept`，`is_nothrow_move_constructible` 变为 `true`，扩容才真正走移动。

```cpp
struct Good {
    Good(Good&&) noexcept;
    Good(const Good&);
};
static_assert(std::is_nothrow_move_constructible<Good>::value);
```

## 不要为了 noexcept 扭曲实现

- 函数内部调用了可能抛异常的代码（包括分配内存、`std::string` 拼接），就不要标 `noexcept`
- 异常中立函数（自己不处理、让异常继续上抛）不能标 `noexcept`
- 严格契约函数如果要抛异常报告前置条件违规，也不能标 `noexcept`
- `noexcept` 是接口的一部分，加上后很难收回：调用方会依赖它，移除会破坏源码兼容

## 记住

- `noexcept` 是函数接口的一部分，调用者可能依赖它
- `noexcept` 函数比非 `noexcept` 更容易优化
- 移动操作、`swap`、内存释放函数、析构函数最适合标 `noexcept`
- 大多数函数是异常中立的，不应标 `noexcept`
