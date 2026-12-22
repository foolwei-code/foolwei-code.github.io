+++
date = '2026-12-22T22:09:00+08:00'
draft = false
title = '对于独占资源使用std::unique_ptr'
summary = 'Effective Modern C++ Item18'
weight = 18
+++

# 条款十八：对于独占资源使用 std::unique_ptr

需要智能指针时，`std::unique_ptr` 通常是首选：默认删除器下大小和原始指针一样，解引用等操作生成的指令也几乎一样，却是**只可移动**的独占所有权抽象。它既能做工厂函数的返回类型，也能无缝转成 `std::shared_ptr`。

---

## 独占所有权语义

- 非空 `std::unique_ptr` 始终拥有其指向的对象
- 移动即转移所有权，源指针被置空
- 不允许拷贝（否则两个指针都认为自己该销毁资源）
- 析构时对所指对象调用 `delete`（默认删除器）

```cpp
std::unique_ptr<Investment> p = makeInvestment(args);   // 独占
// std::unique_ptr<Investment> q = p;                   // 错误：不可拷贝
std::unique_ptr<Investment> q = std::move(p);           // 可以：p 变空
```

---

## 工厂函数返回 unique_ptr

```cpp
class Investment {
public:
    virtual ~Investment();          // 必须虚析构：后面要通过基类指针 delete
};

template<typename... Ts>
std::unique_ptr<Investment> makeInvestment(Ts&&... params);
```

调用方在任意控制流（提前 return、异常）下都不用操心释放：`unique_ptr` 析构时自动销毁对象。

---

## 自定义删除器

若对象销毁前还要记日志，可以给 `unique_ptr` 配一个删除器。删除器类型是 `unique_ptr` 的**第二个模板实参**：

```cpp
auto delInvmt = [](Investment* p) {     // 无状态 lambda
    makeLogEntry(p);
    delete p;
};

template<typename... Ts>
std::unique_ptr<Investment, decltype(delInvmt)>
makeInvestment(Ts&&... params)
{
    std::unique_ptr<Investment, decltype(delInvmt)> pInv(nullptr, delInvmt);

    if (/* 创建 Stock */)
        pInv.reset(new Stock(std::forward<Ts>(params)...));
    else if (/* 创建 Bond */)
        pInv.reset(new Bond(std::forward<Ts>(params)...));
    else if (/* 创建 RealEstate */)
        pInv.reset(new RealEstate(std::forward<Ts>(params)...));

    return pInv;
}
```

几个细节：

- 原始指针不能隐式转成 `unique_ptr`，接管所有权必须显式 `reset(new ...)`
- 删除器形参类型是 `Investment*`，实际删除的是派生类对象，所以基类必须有虚析构
- C++14 起可用返回类型推导，把 lambda 挪进函数内部，接口更干净：

```cpp
template<typename... Ts>
auto makeInvestment(Ts&&... params)          // C++14
{
    auto delInvmt = [](Investment* p) { makeLogEntry(p); delete p; };
    std::unique_ptr<Investment, decltype(delInvmt)> pInv(nullptr, delInvmt);
    // ...
    return pInv;
}
```

### 删除器对大小的影响

| 删除器形式 | `unique_ptr` 大小 |
|---|---|
| 默认 `delete` | 与原始指针相同 |
| 无状态 lambda / 无状态函数对象 | 与原始指针相同（空基类优化） |
| 函数指针 | 原始指针 + 至少一个函数指针大小 |
| 有状态 lambda（捕获较多） | 原始指针 + 捕获状态的大小 |

所以能用无状态 lambda 就别用函数指针。

---

## 数组与转换

```cpp
std::unique_ptr<int[]> arr(new int[10]);   // 数组特化，析构调用 delete[]
arr[3] = 42;                               // 提供 operator[]
```

有 `std::vector`、`std::string` 时很少需要它，主要用来接管 C 风格 API 返回的堆数组。

`unique_ptr` 可以轻松转成 `shared_ptr`：

```cpp
std::shared_ptr<Investment> sp = makeInvestment(args);
```

正因如此，工厂函数返回 `unique_ptr` 最灵活：调用者想要独占就直接用，想要共享就转成 `shared_ptr`，工厂不必猜。

---

## 用函数签名表达所有权

```cpp
void takeOwnership(std::unique_ptr<Widget> w);   // 调用方必须 std::move，所有权转移
void use(const Widget& w);                       // 只读借用
void maybeUse(Widget* w);                        // 可为空、不拥有
```

`unique_ptr` 按值传参表示"函数要接管对象"，调用点必须写 `std::move(p)`，所有权转移在代码上清晰可见。不要用 `const unique_ptr<Widget>&` 来"借用对象"——那会限制调用方必须用 `unique_ptr` 管理，传引用或裸指针更通用。

## 自定义删除器与大小

```cpp
// 无状态 lambda：不增加大小
auto del = [](Widget* p) { delete p; };
static_assert(sizeof(std::unique_ptr<Widget, decltype(del)>) == sizeof(Widget*));

// 函数指针：多一个指针的大小
void delFn(Widget* p);
static_assert(sizeof(std::unique_ptr<Widget, void(*)(Widget*)>) > sizeof(Widget*));

// 有状态 lambda：多出捕获的状态
auto delState = [&log](Widget* p) { log(p); delete p; };
```

删除器类型是 `unique_ptr` 的模板实参，所以不同类型不能放进同一个容器。如果需要在容器里混放不同删除器，用 `shared_ptr`（删除器被类型擦除进控制块）或自定义一个函数对象类型。

## 管理非堆资源

`unique_ptr` 不只能管 `new` 出来的内存，配自定义删除器还能管 `FILE*`、`sqlite3*`、`HANDLE` 等：

```cpp
struct FileCloser {
    void operator()(std::FILE* f) const { if (f) std::fclose(f); }
};
std::unique_ptr<std::FILE, FileCloser> fp(std::fopen("a.txt", "r"));
```

这种写法把 C 资源也纳入 RAII，异常路径自动释放。

## 数组特化

```cpp
std::unique_ptr<int[]> arr(new int[10]);
arr[3] = 42;                    // 提供 operator[]
// std::unique_ptr<int> bad(new int[10]);   // 析构调用 delete 而非 delete[]，UB
```

`unique_ptr<T[]>` 不支持 `operator*`、`operator->`，也不允许隐式转成基类指针；有 `std::vector`/`std::array` 时优先用容器。

## 与 shared_ptr 的转换

```cpp
std::shared_ptr<Widget> sp = std::make_unique<Widget>();   // unique_ptr 右值 → shared_ptr
```

工厂返回 `unique_ptr` 是惯用法：调用方要独占就直接用，要共享就转 `shared_ptr`，转换只发生一次，且没有额外的裸指针暴露。

## 记住

- `std::unique_ptr` 轻量、快速、只可移动，用于独占所有权
- 默认用 `delete` 销毁，支持自定义删除器；有状态删除器和函数指针会增加对象大小
- 从 `std::unique_ptr` 转 `std::shared_ptr` 很简单
