+++
date = '2026-12-22T22:03:00+08:00'
draft = false
title = '使用override声明重写函数'
summary = 'Effective Modern C++ Item12'
weight = 12
+++

# 条款十二：使用 override 声明重写函数

派生类里写一个"看起来像重写"的函数，只要签名差一点，它就变成了一个**新函数**，基类版本照样被调用，编译器还不一定警告。`override` 让这种错误在编译期就暴露出来：它告诉编译器"我确实要重写"，对不上就报错。

---

![图 12-1 重写失败时：不写 override 静默隐藏，写 override 立刻报错](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222235535521.png)

## 重写需要同时满足的条件

- 基类函数必须是 `virtual`
- 函数名完全相同（析构函数除外）
- 形参类型完全相同
- 常量性（`const`）完全相同
- 返回类型与异常说明兼容
- C++11 新增：**引用限定符**也必须相同

```cpp
class Widget {
public:
    void doWork() &;    // 只能由左值 Widget 调用
    void doWork() &&;   // 只能由右值 Widget 调用
};

Widget w;
w.doWork();            // 调用 &
Widget{}.doWork();     // 调用 &&
```

引用限定符不是虚函数专属；但基类虚函数带了 `&`，派生类写成 `&&` 就不构成重写。

---

## 四种"悄悄写错"的典型

```cpp
class Base {
public:
    virtual void mf1() const;
    virtual void mf2(int x);
    virtual void mf3() &;
    void mf4() const;                 // 不是 virtual
};

class Derived : public Base {
public:
    virtual void mf1();               // 少了 const
    virtual void mf2(unsigned int x); // 参数类型不同
    virtual void mf3() &&;            // 引用限定符不同
    void mf4() const;                 // 基类不是 virtual
};
```

四个派生类函数都是**合法**的，但一个也没有重写基类函数。`mf1` 的 `const` 差异、`mf2` 的 `int/unsigned` 差异、`mf3` 的 `&/&&` 差异、`mf4` 基类缺 `virtual`——全都让派生类版本成了独立函数。很多编译器在开启全部警告时也不吭声。

加上 `override` 之后：

```cpp
class Derived : public Base {
public:
    void mf1() const override;        // 编译错误，直到改对为止
    void mf2(int x) override;
    void mf3() & override;
    void mf4() const override;        // Base::mf4 不是虚函数，报错
};
```

如果将来想改基类虚函数的签名，`override` 也是一份现成的体检报告：重编译后有多少派生类报错，就说明改动波及多大。

`override` 是**上下文关键字**：只在成员函数声明末尾才被当作关键字，老代码里叫 `override` 的函数不受影响。同批引入的还有 `final`，可以修饰虚函数（禁止进一步重写）或类（禁止被继承）。

---

## 顺带：引用限定符的实用场景

`Widget` 里有个 `std::vector<double>`，想提供访问函数：

```cpp
class Widget {
public:
    using DataType = std::vector<double>;

    DataType& data() &              // 左值 Widget：返回左值引用
    { return values; }

    DataType data() &&              // 右值 Widget：返回值（可移动）
    { return std::move(values); }

private:
    DataType values;
};

Widget w;
auto vals1 = w.data();              // 拷贝
auto vals2 = Widget{}.data();       // 移动
```

若只写 `DataType& data()`，对临时对象调用 `Widget{}.data()` 也会返回左值引用，`vals2` 只能拷贝构造。用 `&` 和 `&&` 重载后，左值拷贝、右值移动，各得其所。

---

## override 与 final 配合

`final` 修饰虚函数表示禁止进一步重写，修饰类表示禁止被继承：

```cpp
class Base {
public:
    virtual void doWork() final;     // 派生类再写 doWork 会编译失败
};

class Derived final : public Base {  // 不能被继承
};
```

编译器知道 `doWork` 不会再被重写、`Derived` 不会被继承后，可以做去虚化（devirtualization）和内联，这是 `final` 的性能收益。

## 协变返回类型

重写允许返回类型"更具体"：基类返回 `Base*`，派生类可以返回 `Derived*`（引用同理），前提是 `Derived` 公开继承 `Base`。这不违反"返回类型兼容"的要求。

## 异常说明与引用限定

- 派生类重写的异常说明不能比基类更宽松：基类 `noexcept`，派生类也必须是 `noexcept`；反过来基类不抛、派生类声明可能抛则编译失败
- 引用限定符必须一致：基类 `void f() &`，派生类写 `void f() &&` 不是重写
- `const`、`volatile` 限定必须一致
- 返回类型、参数类型必须一致（协变返回除外）

## 一张排错表

| 派生类写法 | 为什么不是重写 |
|---|---|
| `void f()` 对 `virtual void f() const` | 少了 `const` |
| `void f(unsigned)` 对 `virtual void f(int)` | 参数类型不同，是重载/新函数 |
| `void f() &&` 对 `virtual void f() &` | 引用限定符不同 |
| `void f() const` 对 `void f() const` | 基类不是 `virtual` |
| `void f() override` 对 `virtual void f() const` | `override` 让编译器直接报错 |

记住：**写了 `override` 还编译通过，才说明真的重写上了**。

## 记住

- 重写虚函数一律加 `override`
- 重写要求：`virtual`、名字、形参、`const`、引用限定符、返回类型兼容全部一致
- 引用限定符可以区分 `*this` 是左值还是右值，从而决定返回左值引用还是值
