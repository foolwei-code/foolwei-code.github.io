+++
date = '2026-12-22T22:06:00+08:00'
draft = false
title = '尽可能的使用constexpr'
summary = 'Effective Modern C++ Item15'
weight = 15
+++

# 条款十五：尽可能使用 constexpr

`constexpr` 用在对象上，是"编译期已知的 `const`"；用在函数上，意思是"**如果实参都是编译期常量，结果也能在编译期算出**"，同样的函数在运行时调用也完全正常。一个函数、一份代码，同时覆盖编译期和运行时两种场景。

---

## constexpr 对象：编译期常量的入场券

```cpp
int sz;
constexpr auto arraySize1 = sz;     // 错误：sz 编译期不可知
std::array<int, sz> data1;          // 错误

constexpr auto arraySize2 = 10;     // 正确
std::array<int, arraySize2> data2;  // 正确
```

对比 `const`：

```cpp
const auto arraySize = sz;          // 正确，但值仍是运行期决定
std::array<int, arraySize> data;    // 错误：arraySize 不是常量表达式
```

所有 `constexpr` 对象都是 `const`，反之不成立。数组长度、模板实参、枚举值、`alignas` 等位置要求**整型常量表达式**，只有 `constexpr` 能保证。

---

## constexpr 函数：两种调用方式

```cpp
constexpr int pow(int base, int exp) noexcept   // 这里 noexcept 是另一回事
{
    return exp == 0 ? 1 : base * pow(base, exp - 1);   // C++11 写法
}

constexpr auto numConds = 5;
std::array<int, pow(3, numConds)> results;   // 编译期算出 3^5 = 243

auto base = readFromDB("base");
auto exp  = readFromDB("exponent");
auto baseToExp = pow(base, exp);             // 运行期调用同一个函数
```

标准库 `std::pow` 不能用于此：它面向浮点，且不是 `constexpr`。自己写一个就行。

C++11 对 `constexpr` 函数限制很紧：函数体只能有一条 `return`，想表达分支用 `?:`、想循环用递归。C++14 放宽为可以写局部变量、循环、多条语句：

```cpp
constexpr int pow(int base, int exp) noexcept   // C++14
{
    auto result = 1;
    for (int i = 0; i < exp; ++i) result *= base;
    return result;
}
```

---

## constexpr 与用户定义类型

构造函数和成员函数也可以是 `constexpr`，这样的类叫字面值类型（literal type）：

```cpp
class Point {
public:
    constexpr Point(double xVal = 0, double yVal = 0) noexcept
        : x(xVal), y(yVal) {}

    constexpr double xValue() const noexcept { return x; }
    constexpr double yValue() const noexcept { return y; }

    void setX(double newX) noexcept { x = newX; }
    void setY(double newY) noexcept { y = newY; }

private:
    double x, y;
};

constexpr Point p1(9.4, 27.7);      // 编译期构造
constexpr Point p2(28.8, 5.3);

constexpr Point midpoint(const Point& a, const Point& b) noexcept
{
    return { (a.xValue() + b.xValue()) / 2,
             (a.yValue() + b.yValue()) / 2 };
}

constexpr auto mid = midpoint(p1, p2);   // 整个计算在编译期完成
```

`mid` 甚至能参与模板实参或枚举值的常量表达式（`static_cast<int>(mid.xValue() * 10)` 这类）。

C++11 里 `setX/setY` 不能是 `constexpr`：`constexpr` 成员函数隐式 `const`，且 `void` 不是字面值类型。C++14 两条都放开：

```cpp
constexpr void setX(double newX) noexcept { x = newX; }   // C++14
constexpr void setY(double newY) noexcept { y = newY; }

constexpr Point reflection(const Point& p) noexcept
{
    Point result;
    result.setX(-p.xValue());
    result.setY(-p.yValue());
    return result;
}

constexpr auto reflectedMid = reflection(mid);   // (-19.1, -16.5)，编译期已知
```

---

## 注意：constexpr 也是接口的一部分

把对象或函数声明为 `constexpr`，等于承诺"它可以用于要求常量表达式的地方"。之后若想反悔（比如给函数加一行日志 I/O，而 `constexpr` 函数里不允许），会破坏所有依赖它的客户端代码。所以"尽可能使用"意味着**愿意长期维持这份约束**。

---

## 从 C++11 到 C++20：constexpr 的放宽路线

| 标准 | 变化 |
|---|---|
| C++11 | 函数体只能一条 `return`；可用 `?:` 和递归；`constexpr` 成员函数隐式 `const`；不能返回 `void` |
| C++14 | 允许局部变量、循环、多条语句、`if/switch`；成员函数不再隐式 `const`；可返回 `void` |
| C++17 | `constexpr` lambda（`operator()` 在可能时隐式 `constexpr`）；`static constexpr` 数据成员隐式 `inline` |
| C++20 | `consteval`（必须编译期求值）、`constinit`（必须静态初始化）、`std::vector`/`std::string` 可在常量求值中使用 |

```cpp
constexpr int factorial(int n)          // C++14 风格
{
    int result = 1;
    for (int i = 2; i <= n; ++i) result *= i;
    return result;
}

static_assert(factorial(5) == 120);     // 编译期求值

int n = 6;
int r = factorial(n);                   // 同一函数，运行期求值
```

## constexpr 不等于"一定在编译期算"

`constexpr` 函数只是"**可以**在常量求值环境中调用"。是否真的编译期计算，取决于调用上下文：

- 用在 `static_assert`、模板实参、数组长度、`constexpr` 变量初始化中 → 必须编译期求值，做不到就编译错误
- 用运行期变量调用 → 正常生成运行时代码

```cpp
constexpr auto n = factorial(5);   // 编译期
int k = readInput();
auto m = factorial(k);             // 运行期，仍然合法
```

也正因如此，同一个 `constexpr` 函数在常量求值中如果触发未定义行为（越界、有符号溢出），编译器必须报错——这反而是一层编译期检查。

## 什么时候不该加 constexpr

- 函数内部要做 I/O、动态分配（C++20 前）、调用非 `constexpr` 的第三方库 → 加不上
- 接口一旦声明 `constexpr`，以后想加日志、改实现都会受限，可能破坏所有依赖常量求值的调用方
- 大型计算全部塞进编译期会显著拖慢编译速度，权衡收益

## 小练习：编译期查表

```cpp
constexpr std::array<int, 6> squares()
{
    std::array<int, 6> a{};
    for (int i = 0; i < 6; ++i) a[i] = i * i;
    return a;
}

constexpr auto sq = squares();
static_assert(sq[5] == 25);
```

C++17 起 `std::array` 的操作是 `constexpr` 的，这种"编译期生成常量表、运行期零成本查表"的写法在嵌入式和高性能场景很常见。

## 记住

- `constexpr` 对象是 `const`，且由编译期已知的值初始化
- 传入编译期常量时，`constexpr` 函数产出编译期结果；传入运行期值时照常运行
- `constexpr` 对象和函数可用场景比非 `constexpr` 更广
- `constexpr` 是对象和函数接口的一部分，加上去就要准备一直守住
