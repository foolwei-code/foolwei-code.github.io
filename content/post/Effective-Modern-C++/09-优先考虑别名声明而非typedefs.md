+++
date = '2026-12-22T22:00:00+08:00'
draft = false
title = '优先考虑别名声明而非typedefs'
summary = 'Effective Modern C++ Item9'
weight = 9
+++

# 条款九：优先考虑别名声明而非 typedef

`typedef` 能做到的事，`using` 别名声明都能做到；而别名声明能做的模板化别名，`typedef` 做不到。除此之外，别名模板在模板内部还省掉了 `typename` 和 `::type` 两个包袱。

---

## 基本写法：两者等价

```cpp
typedef
    std::unique_ptr<std::unordered_map<std::string, std::string>>
    UPtrMapSS;

using UPtrMapSS =
    std::unique_ptr<std::unordered_map<std::string, std::string>>;
```

函数指针别名是很多人偏爱 `using` 的第一个理由——名字写在左边，而不是埋在中间：

```cpp
// FP 是指向函数的指针，函数接受 int 和 const std::string&，无返回值
typedef void (*FP)(int, const std::string&);
using FP = void (*)(int, const std::string&);
```

但真正让别名声明胜出的是**模板**。

---

## 别名模板：typedef 的硬伤

```cpp
template<typename T>
using MyAllocList = std::list<T, MyAlloc<T>>;   // MyAllocList<T> 就是 std::list<T, MyAlloc<T>>

MyAllocList<Widget> lw;                          // 用户代码，直接就是类型名
```

用 `typedef` 表达同一件事，只能把 typedef 塞进一个模板化的 struct：

```cpp
template<typename T>
struct MyAllocList {
    typedef std::list<T, MyAlloc<T>> type;       // MyAllocList<T>::type 才是类型名
};

MyAllocList<Widget>::type lw;
```

麻烦还不止多打几个字。在模板里拿它声明成员变量时，因为 `MyAllocList<T>::type` 是**依赖类型**（dependent type），必须在前面加 `typename`：

```cpp
template<typename T>
class Widget {
private:
    typename MyAllocList<T>::type list;          // 必须写 typename
};
```

换成别名模板后，`MyAllocList<T>` 由别名模板产生，**必然是一个类型名**，既不需要也不允许加 `typename`：

```cpp
template<typename T>
class Widget {
private:
    MyAllocList<T> list;                         // 没有 typename，也没有 ::type
};
```

---

## 为什么 typedef 版本非要 typename 不可

因为编译器无法确认 `MyAllocList<T>::type` 一定是类型。别名模板没有特化这一说，名字一定代表类型；而类模板可以特化，某个特化版本完全可以把 `type` 定义成别的东西：

```cpp
class Wine { /* ... */ };

template<>                          // T 为 Wine 的特化
class MyAllocList<Wine> {
private:
    enum class WineType { White, Red, Rose };
    WineType type;                  // 这个特化里，type 是数据成员！
};
```

若 `Widget` 用 `Wine` 实例化，`MyAllocList<Wine>::type` 就不是类型。所以编译器只能要求你写 `typename`，声明"这里我要的是类型"。

---

## 延伸到 type traits

模板元编程里经常要对类型做变换：去掉 `const`、去掉引用、加左值引用。C++11 把它们做成了 `<type_traits>` 里的类型特征：

```cpp
std::remove_const<T>::type          // const T -> T
std::remove_reference<T>::type      // T& / T&& -> T
std::add_lvalue_reference<T>::type  // T -> T&
```

这些 traits 在 C++11 里就是用"模板 struct 里嵌套 typedef"实现的，所以模板里用它们同样要写 `typename`，同样拖着一个 `::type`。C++14 干脆给每个变换补了别名模板版本，后缀改成 `_t`：

```cpp
std::remove_const<T>::type          // C++11 写法
std::remove_const_t<T>              // C++14 等价
std::remove_reference_t<T>          // C++14
std::add_lvalue_reference_t<T>      // C++14
```

没有 C++14 也能自己仿写，只需 C++11 的语言特性：

```cpp
template <class T>
using remove_const_t = typename remove_const<T>::type;

template <class T>
using remove_reference_t = typename remove_reference<T>::type;
```

注意等号右边仍然要 `typename`——因为 `remove_const<T>::type` 来自老的 typedef 风格实现。别名模板只是把这份麻烦一次性封装掉了。

---

## 别名模板不能特化

别名模板用起来像"模板化的 typedef"，但它**不能偏特化，也不能显式特化**：

```cpp
template<typename T>
using MyList = std::list<T, MyAlloc<T>>;

// template<> using MyList<Wine> = std::vector<Wine>;   // 错误：别名模板不能特化
```

确实需要按类型分支时，退回类模板 + 嵌套 `using`，再在外面包一层别名：

```cpp
template<typename T>
struct ListTraits {
    using type = std::list<T, MyAlloc<T>>;
};

template<>
struct ListTraits<Wine> {
    using type = std::vector<Wine>;
};

template<typename T>
using MyList = typename ListTraits<T>::type;   // 对外仍然是简洁的别名模板
```

## using 的其他常见用法

- **引入基类成员**，避免派生类同名函数隐藏基类重载：`using Base::foo;`
- **类内别名模板**：`template<typename T> using Vec = std::vector<T>;`
- **C++14 的 `_t` 别名**：`std::remove_reference_t<T>`；C++17 又补了 `_v` 变量模板，如 `std::is_same_v<A, B>`
- `using namespace std;` 是 using 指令，和类型别名无关

## 对照小结

| 能力 | `typedef` | `using` 别名声明 |
|---|---|---|
| 普通类型别名 | 支持 | 支持 |
| 函数指针可读性 | 名字在中间 | 名字在左边 |
| 模板化别名 | 不支持，要套 struct | 支持（别名模板） |
| 模板内使用 | 依赖类型要 `typename ...::type` | 直接用，不需要 `typename` |
| 偏特化/显式特化 | 类模板可以 | 别名模板不可以 |

## 记住

- `typedef` 不支持模板化，别名声明支持（别名模板）
- 别名模板避免 `::type` 后缀，在模板中也不需要 `typename`
- C++14 为所有 C++11 类型变换提供了 `_t` 别名版本，优先用它们
