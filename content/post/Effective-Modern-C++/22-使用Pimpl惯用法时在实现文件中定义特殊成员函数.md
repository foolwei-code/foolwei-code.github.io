+++
date = '2026-12-22T22:13:00+08:00'
draft = false
title = '使用Pimpl惯用法时在实现文件中定义特殊成员函数'
summary = 'Effective Modern C++ Item22'
weight = 22
+++

# 条款二十二：使用 Pimpl 惯用法时，在实现文件中定义特殊成员函数

Pimpl 用"指向实现的指针"替换数据成员，把头文件依赖降到最低。用 `unique_ptr<Impl>` 管理时，编译器在生成析构和移动操作的位置必须看到 `Impl` 的完整定义——所以析构、移动（以及需要深拷贝的拷贝操作）都要在头文件声明、在 `.cpp` 里定义。

---

## 为什么用 Pimpl

```cpp
class Widget {                      // widget.h
public:
    Widget();
private:
    std::string name;
    std::vector<double> data;
    Gadget g1, g2, g3;              // gadget.h 可能经常改
};
```

`widget.h` 必须包含 `<string>`、`<vector>`、`gadget.h`，所有使用者都背上这些依赖。Pimpl 改成：

```cpp
class Widget {                      // widget.h
public:
    Widget();
    ~Widget();                      // 只声明
    Widget(Widget&& rhs);           // 只声明
    Widget& operator=(Widget&& rhs);
    Widget(const Widget& rhs);      // 只声明（需要深拷贝）
    Widget& operator=(const Widget& rhs);
private:
    struct Impl;                    // 不完整类型
    std::unique_ptr<Impl> pImpl;    // 独占所有权，首选 unique_ptr
};
```

```cpp
// widget.cpp
#include "widget.h"
#include "gadget.h"
#include <string>
#include <vector>

struct Widget::Impl {               // 完整定义只出现在这里
    std::string name;
    std::vector<double> data;
    Gadget g1, g2, g3;
};

Widget::Widget() : pImpl(std::make_unique<Impl>()) {}

Widget::~Widget() = default;        // Impl 已完整，可以生成 delete
Widget::Widget(Widget&&) = default;
Widget& Widget::operator=(Widget&&) = default;

Widget::Widget(const Widget& rhs)
    : pImpl(std::make_unique<Impl>(*rhs.pImpl)) {}

Widget& Widget::operator=(const Widget& rhs)
{
    *pImpl = *rhs.pImpl;            // 利用 Impl 自动生成的拷贝赋值
    return *this;
}
```

---

## 不写析构为什么会编译失败

头文件里只写 `std::unique_ptr<Impl> pImpl;`、不声明析构，编译器会生成一个 inline 析构函数，在里面调用 `unique_ptr<Impl>` 的析构。默认删除器对 `Impl*` 执行 `delete`，而生成这段代码的位置（头文件里）`Impl` 还是**不完整类型**——`static_assert` 失败，报错通常提到 `sizeof` 或 `delete` 用于不完整类型。

把析构函数声明在头文件、定义在 `Impl` 定义之后的 `.cpp` 里，问题消失。函数体写 `= default` 即可，既表达"用编译器生成的版本"，又把生成位置挪到了能看到完整类型的地方。

移动操作同理：声明析构会抑制移动操作的自动生成（条款 17），需要显式声明；而默认的移动赋值在赋值前要销毁旧的 `pImpl` 所指对象，同样要求 `Impl` 完整。所以移动操作也要在 `.cpp` 里 `= default`。

拷贝操作则必须手写：`unique_ptr` 不可拷贝，编译器不会生成拷贝；即使生成也只是浅拷贝指针，而我们需要的是深拷贝 `Impl`。

---

## 换成 shared_ptr 会怎样

```cpp
class Widget {
public:
    Widget();
    // 没有析构、没有移动声明
private:
    struct Impl;
    std::shared_ptr<Impl> pImpl;
};
```

`Widget w1; auto w2(std::move(w1));` 直接编译通过，也不需要 `Impl` 完整。原因：`shared_ptr` 的删除器类型不是智能指针类型的一部分，删除动作在构造控制块时就绑定了，生成 `Widget` 特殊成员函数时不需要看到 `Impl` 的定义。

代价是 `shared_ptr` 本身更大、控制块有额外开销。Pimpl 里 `Widget` 对 `Impl` 是独占关系，`unique_ptr` 语义更贴切、效率更高；`shared_ptr` 胜在省事。

---

## 完整可编译的 Pimpl 骨架

```cpp
// widget.h
#pragma once
#include <memory>
#include <string>

class Widget {
public:
    Widget();
    ~Widget();
    Widget(Widget&&) noexcept;
    Widget& operator=(Widget&&) noexcept;
    Widget(const Widget&);
    Widget& operator=(const Widget&);

    void setName(std::string name);
    std::string name() const;

private:
    struct Impl;
    std::unique_ptr<Impl> pImpl;
};
```

```cpp
// widget.cpp
#include "widget.h"
#include <vector>

struct Widget::Impl {
    std::string name;
    std::vector<double> data;
};

Widget::Widget() : pImpl(std::make_unique<Impl>()) {}
Widget::~Widget() = default;
Widget::Widget(Widget&&) noexcept = default;
Widget& Widget::operator=(Widget&&) noexcept = default;

Widget::Widget(const Widget& rhs)
    : pImpl(std::make_unique<Impl>(*rhs.pImpl)) {}

Widget& Widget::operator=(const Widget& rhs)
{
    *pImpl = *rhs.pImpl;
    return *this;
}

void Widget::setName(std::string name) { pImpl->name = std::move(name); }
std::string Widget::name() const { return pImpl->name; }
```

客户端只包含 `widget.h`，看不到 `<vector>` 和 `Impl` 的成员；`Impl` 改布局只需重编 `widget.cpp`。

## 为什么移动操作也要放到 cpp

- 移动构造：编译器生成的版本在异常路径上可能需要销毁已移动的成员，销毁 `unique_ptr<Impl>` 需要 `Impl` 完整
- 移动赋值：赋值前要销毁旧的 `pImpl` 所指对象，同样需要完整类型
- 析构：`unique_ptr` 默认删除器对 `Impl*` 执行 `delete`，生成代码处必须看到 `Impl` 的定义

`= default` 写在 `.cpp` 里，生成位置就落到了 `Impl` 定义之后。

## 拷贝的两种策略

- **深拷贝**：`std::make_unique<Impl>(*rhs.pImpl)`，两个 `Widget` 互不影响
- **写时复制 / 共享**：改用 `shared_ptr<Impl>`，拷贝只增加引用计数；但语义变成共享状态，且失去 `unique_ptr` 的零开销

`unique_ptr` 的独占语义与 Pimpl 最匹配，代价是必须手写五个特殊成员函数（或至少声明-定义分离）。

## 代价与替代方案

- 每次访问成员多一次指针间接寻址，缓存局部性变差
- 构造时多一次 `Impl` 堆分配
- 虚接口（抽象基类 + 工厂）也能隔离实现，但虚调用开销更大，且接口要提前设计

Pimpl 适合"头文件很重、编译时间敏感、实现经常改动"的库；小类或性能热路径上的类要权衡。

## 记住

- Pimpl 通过把实现依赖从头文件挪到 `.cpp`，减少编译时间和重编范围
- `unique_ptr` 作 `pImpl` 时，析构、移动操作要在头文件声明、在实现文件定义（可 `= default`）；拷贝操作需手写深拷贝
- 这条只针对 `unique_ptr`；`shared_ptr` 不需要这套声明-定义分离
