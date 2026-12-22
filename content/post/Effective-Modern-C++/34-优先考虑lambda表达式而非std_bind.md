+++
date = '2026-12-22T22:25:00+08:00'
draft = false
title = '优先考虑lambda表达式而非std_bind'
summary = 'Effective Modern C++ Item34'
weight = 34
+++

# 条款三十四：优先考虑 lambda 而非 std::bind

C++14 之后 `std::bind` 几乎没有合理用例：lambda 更易读、语义更直接、更容易内联。`std::bind` 的占位符 `_1`、参数求值时机、重载决议、捕获方式都要靠记忆，而 lambda 把这些全写在脸上。

---

## 求值时机：bind 的经典坑

```cpp
using Time = std::chrono::steady_clock::time_point;
enum class Sound { Beep, Siren, Whistle };
using Duration = std::chrono::steady_clock::duration;
void setAlarm(Time t, Sound s, Duration d);

// lambda：调用 setSoundL 时才计算 now() + 1h
auto setSoundL = [](Sound s) {
    using namespace std::chrono;
    setAlarm(steady_clock::now() + hours(1), s, seconds(30));
};

// bind：now() + 1h 在 std::bind 调用时就求值并存入 bind 对象！
auto setSoundB = std::bind(setAlarm,
                           steady_clock::now() + 1h,   // 错误
                           _1, 30s);
```

结果是闹钟在**创建 bind 对象后一小时**响，而不是调用时一小时。正确写法要把表达式也 bind 起来：

```cpp
auto setSoundB = std::bind(setAlarm,
                           std::bind(std::plus<>(), std::bind(steady_clock::now), 1h),
                           _1, 30s);
```

lambda 里就是普通函数调用，一眼看懂。

---

## 重载与内联

`setAlarm` 重载了四参数版本后：

```cpp
auto setSoundB = std::bind(setAlarm, ..., _1, 30s);   // 错误：哪个 setAlarm？
```

必须显式转成函数指针：

```cpp
using SetAlarm3ParamType = void (*)(Time, Sound, Duration);
auto setSoundB = std::bind(static_cast<SetAlarm3ParamType>(setAlarm), ..., _1, 30s);
```

lambda 直接按实参个数选重载，而且调用是直接调用，**容易被内联**；bind 通过函数指针调用，内联机会小，性能可能更差。

---

## 捕获方式不透明

```cpp
auto compressRateB = std::bind(compress, w, _1);   // w 是拷贝还是引用？
```

`std::bind` 总是拷贝实参，要引用必须 `std::ref(w)`——代码上看不出来。lambda 明明白白：

```cpp
auto compressRateL = [w](CompLevel lev) { return compress(w, lev); };   // 按值
```

另外 bind 对象调用时，传给它的实参是通过完美转发传递的；lambda 的形参按值还是按引用也一目了然。

---

## 可读性：between

```cpp
// lambda
auto betweenL = [lowVal, highVal](const auto& val)
{ return lowVal <= val && val <= highVal; };

// bind
auto betweenB = std::bind(std::logical_and<>(),
                          std::bind(std::less_equal<>(), lowVal, _1),
                          std::bind(std::less_equal<>(), _1, highVal));
```

后者要对着 `_1` 的位置推演半天。

---

## C++11 里 bind 仍有用的两个场景

1. **移动捕获**：C++11 lambda 不能移动捕获，用 `std::bind` + lambda 模拟（条款 32）；C++14 初始化捕获后不再需要
2. **多态函数对象**：绑定带模板 `operator()` 的对象：

```cpp
PolyWidget pw;
auto boundPW = std::bind(pw, _1);
boundPW(1930);
boundPW("Rosebud");
```

C++14 的 `auto` 形参 lambda 也能做到：

```cpp
auto boundPW = [pw](const auto& param) { pw(param); };
```

---

## 拆解 betweenB 的求值

```cpp
auto betweenB = std::bind(std::logical_and<>(),
                          std::bind(std::less_equal<>(), lowVal, _1),
                          std::bind(std::less_equal<>(), _1, highVal));
```

调用 `betweenB(x)` 时：

1. 最外层 bind 对象被调用，传入 `x`
2. 外层 `_1` 被替换成 `x`，其余嵌套 bind 对象在调用时展开
3. 第一个内层 bind 计算 `lowVal <= x`，第二个计算 `x <= highVal`
4. `std::logical_and<>` 对两个结果求与

`lowVal`、`highVal` 在创建 `betweenB` 时就被拷贝进各层 bind 对象；`x` 直到调用才确定。lambda 版本把这三步写成一行表达式，读起来就是数学定义。

---

## 求值时机速查

| 对象 | 何时求值 |
|---|---|
| bind 的普通实参 | 调用 `std::bind` 时求值并拷贝/移动进 bind 对象 |
| 占位符 `_1`、`_2` | 调用 bind 对象时用调用实参替换 |
| 嵌套 bind 对象 | 外层被调用时，内层按需展开求值 |
| lambda 捕获的表达式 | 创建 lambda 时求值一次 |
| lambda 体内的表达式 | 每次调用时求值 |

---

## 成员函数与重载

```cpp
// bind：需要写成员指针，对象语义靠指针/ref 区分
auto call = std::bind(&Widget::process, &w, _1);

// lambda：直接调用，对象怎么捕获一眼可见
auto callL = [&w](auto&& x) { return w.process(std::forward<decltype(x)>(x)); };
```

如果 `process` 有重载，bind 还得先 `static_cast` 到确定的成员函数指针类型；lambda 由实参类型直接选重载。

---

## 性能差异

- lambda 的 `operator()` 是普通函数体，编译器通常直接内联
- `std::bind` 返回的对象内部通过函数指针调用目标函数，内联需要编译器证明指针不变，机会小得多；嵌套 bind 还会增加多层调用和对象拷贝
- 实际差距取决于编译器优化和调用频率，但在热路径上 lambda 通常更快；想验证可以用 quick-bench 对比

---

## C++14 之后：bind_front / bind_back

C++20 引入 `std::bind_front`，C++23 引入 `std::bind_back`，把参数绑定到前/后位置，不用占位符：

```cpp
auto f = std::bind_front(process, widget);
// 等价于 [w = widget](auto&&... xs) { return process(w, xs...); }
```

它们解决的是"固定前几个参数"这一小类场景，语义比 `std::bind` 清楚，但仍然没有 lambda 灵活（无法绑定中间参数或做表达式运算）。

---

## bind 到 lambda 的迁移对照

| bind 写法 | lambda 写法 |
|---|---|
| `std::bind(f, a, _1)` | `[a](auto&& x) { return f(a, std::forward<decltype(x)>(x)); }` |
| `std::bind(f, _2, _1)` | `[](auto&& a, auto&& b) { return f(b, a); }` |
| `std::bind(&C::m, obj, _1)` | `[obj](auto&& x) { return obj.m(x); }` |
| `std::bind(f, std::ref(a), _1)` | `[&a](auto&& x) { return f(a, x); }` |

---

## 记住

- 相比 `std::bind`，lambda 更易读、更有表达力、可能更高效
- 只在 C++11 中，`std::bind` 对移动捕获和绑定多态函数对象有用；C++14 起这两个场景也被 lambda 覆盖
