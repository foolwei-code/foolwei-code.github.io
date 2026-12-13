+++
date = '2026-12-10T23:46:34+08:00'
draft = false
title = '优先考虑nullptr而非NULL或0'
summary = 'Effective Modern C++'
weight = 8
+++

# 条款八：优先考虑 nullptr 而非 0 和 NULL

`0` 是 `int`，`NULL` 是实现定义的整型（可能是 `int`，也可能是 `long`），两者**都不是指针类型**。C++ 只在别无选择时才把 `0` 解释为空指针，这是最后的退路。`nullptr` 则是 `std::nullptr_t` 类型的值，可隐式转换为任意指针类型，且不会被当作整型。

---

## 重载决议的坑

```cpp
void f(int);
void f(bool);
void f(void*);

f(0);        // 调 f(int)，不是 f(void*)
f(NULL);     // 通常调 f(int)，可能编译失败，绝不调 f(void*)
f(nullptr);  // 调 f(void*)
```

`NULL` 若定义为 `0L`，调用会有二义性（`long→int`、`long→bool`、`0L→void*` 一样好）。源码意图是"用空指针调 f"，实际表达却是"用整型调 f"。这导致 C++98 起就有一条准则：**避免同时重载指针和整型**。

---

## 表意明确

```cpp
auto result = findRecord(...);
if (result == 0) { ... }       // result 是整型还是指针？看不出来
if (result == nullptr) { ... } // 一定是指针
```

## 模板中的关键差异

```cpp
template<typename FuncType, typename MuxType, typename PtrType>
decltype(auto) lockAndCall(FuncType func, MuxType& mutex, PtrType ptr)
{
    MuxGuard g(mutex);
    return func(ptr);
}

auto r1 = lockAndCall(f1, f1m, 0);        // 错误！ptr 推导为 int
auto r2 = lockAndCall(f2, f2m, NULL);     // 错误！ptr 推导为整型
auto r3 = lockAndCall(f3, f3m, nullptr);  // 正确，ptr 为 std::nullptr_t
```

模板类型推导会把 `0` 推为 `int`、`NULL` 推为整型，而 `f1` 期待 `std::shared_ptr<Widget>`、`f2` 期待 `std::unique_ptr<Widget>`，类型不匹配。`nullptr` 被推为 `std::nullptr_t`，传给 `f3` 时隐式转为 `Widget*`，没有问题。

模板不会对 `0` 和 `NULL` 做特殊转换——它拿到什么类型就是什么类型。这正是 `nullptr` 在泛型代码中不可替代的原因。

---

## 记住

- 需要空指针时用 `nullptr`，不用 `0` 或 `NULL`

- 避免同时重载指针和整型
