+++
date = '2026-12-29T22:10:00+08:00'
draft = false
title = 'Nginx 核心组件复用与 Filter 过滤器模块实现：从 11 阶段状态机到零拷贝响应加工'
summary = '围绕 Nginx HTTP 11 个请求处理阶段状态机、ngx_str_t 与 ngx_pool_t 内存池独立抽离编译（含完整 Makefile 与链接报错排查），以及从零编写并编译 ngx_http_prefix_filter_module 过滤器模块，实测验证 Content-Length 修正（28→101 字节）与 ngx_chain_t 零拷贝拼接；代码位于 /root/study/middleware/nginx/02-components-and-filter'
weight = 5
+++

## 引子：从“会用配置”到“能改响应”之间隔着什么？

上一篇我们用 `nginx.conf` 搭好了反向代理和负载均衡。但当业务提出下面这类需求时，单靠配置文件往往捉襟见肘：

- 想把 Nginx 里设计极其精良的**字符串 `ngx_str_t`、内存池 `ngx_pool_t`** 抽出来，直接用到自己的 C/C++ 项目里；
- 想在所有经过网关的 HTML 页面头部统一注入一段横幅/注释、对响应体做脱敏、或者按自定义规则做黑白名单拦截。

要做到这两件事，需要打通两层认知：**Nginx 如何把一个 HTTP 请求拆成 11 个阶段（Phase）**，以及 **Filter 过滤器模块如何在不拷贝原响应的前提下，通过 `ngx_chain_t` 链表加工响应数据**。

本篇对照课程笔记（《4.5.2 Nginx 过滤器模块实现》）与 Nginx 官方开发指南，在服务器的 `/root/study/middleware/nginx/02-components-and-filter` 完整实现了两部分代码：

1. `standalone/`：脱离 Nginx 主框架，独立编译运行 `ngx_str_t` 与 `ngx_pool_t` 的 C 程序与 `Makefile`；
2. `ngx_http_prefix_filter_module/`：真正编进 Nginx 1.26.2 的自定义 HTTP **Filter 过滤器模块**，实测将 28 字节页面精准加工为 101 字节并自动修正 `Content-Length`。

---

## 一、HTTP 请求处理的 11 个阶段（Phase）与黑白名单

当浏览器发来一个 HTTP 请求，Nginx 并不是用一个大 `if-else` 一把梭处理完，而是把整个生命周期切成了 **11 个顺序阶段**（定义在 `src/http/ngx_http_core_module.h` 的 `ngx_http_phases` 枚举中）：

![Nginx HTTP 请求处理 11 阶段状态机](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261229220045178.png)

初学者不必死记硬背这 11 个英文名，只要先抓住 **4 个最关键的落脚点**：

| 序号 | 阶段名 | 什么时候触发 | 典型模块 / 用途 |
| --- | --- | --- | --- |
| 1 | `NGX_HTTP_POST_READ_PHASE` | 刚读完 HTTP 请求头 | `realip` 模块获取真实客户端 IP |
| 3 | `NGX_HTTP_FIND_CONFIG_PHASE` | 根据 URI 匹配最合适的 `location` | 核心路由匹配（不可注册第三方回调） |
| 6–7 | `PREACCESS` / `ACCESS_PHASE` | 匹配完 `location` 后、生成内容前 | `limit_req` 限流、`allow/deny` IP 黑白名单、鉴权 |
| 10 | `NGX_HTTP_CONTENT_PHASE` | 真正产生响应内容 | 静态文件、`proxy_pass`、自定义 Handler 模块 |
| 11 | `NGX_HTTP_LOG_PHASE` | 响应发送完毕后 | 写入 `access_log` |

> **小纠偏**：课程笔记把 `POST_READ_PHASE` 描述为“TCP 连接建立后立即执行”。严格来说（依据 Nginx 官方开发指南），`POST_READ_PHASE` 是在**读完并解析完 HTTP 请求头之后**执行的第一个 HTTP 阶段；真正的纯 TCP 建连阶段尚未进入 HTTP 状态机。

理解了这 11 个阶段，**黑白名单的三层防御**就一目了然：
- **防恶意压测（如 `wrk` 刷流量）**：尽量靠前在 `POST_READ` / `ACCESS` 层按 IP 拦截，甚至直接交给防火墙/iptables，把恶意请求挡在业务之前；
- **防敏感接口越权**：在 `ACCESS` 层结合已匹配的 `location` 与请求头拦截特定资源；
- **防特定账号滥用**：需要读取 Cookie/Token/Body 校验用户身份，适合在鉴权子请求或业务层拦截。

---

## 二、抽离 Nginx 核心组件：`ngx_str_t` 与 `ngx_pool_t` 实战

Nginx 源码 `src/core/` 下藏着一整套工业级 C 语言基础库：字符串 `ngx_str_t`、内存池 `ngx_pool_t`、动态数组 `ngx_array_t`、链表 `ngx_list_t`、哈希表 `ngx_hash_t`、红黑树 `ngx_rbtree_t`、原子操作 `ngx_atomic_t` 等。把它们单独抽出来编译运行，是读懂 Nginx 源码最好的热身方式。

![Nginx 核心数据结构 ngx_str_t 与 ngx_pool_t 内存池布局](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261229220049416.jpg)

### 2.1 `ngx_str_t`：为什么不用 C 语言的 `char *`？

C 字符串依赖末尾的 `\0` 判断结束，每次 `strlen()` 都是 $O(n)$，且无法安全存储包含 `\0` 的二进制数据。Nginx 的定义非常克制：

```c
typedef struct {
    size_t      len;
    u_char     *data;
} ngx_str_t;
```

- **二进制安全**：靠 `len` 界定边界，不要求 `data` 以 `\0` 结尾，直接切分 HTTP 请求缓冲区（零拷贝切片）极其方便；
- **打印注意**：正因为不一定有 `\0`，用 `printf` 打印时应写成 `printf("%.*s", (int)s.len, s.data)`，而不要直接 `%s`。

### 2.2 `ngx_pool_t`：为什么小块内存“只分配、不单独释放”？

一个 HTTP 请求生命周期很短（几毫秒），期间却会产生几十次小内存分配（解析头、存 URI、建缓冲区）。如果每次都调 `malloc`/`free`，既慢又容易碎片化或泄漏。Nginx 的做法是**每个请求绑定一个专属内存池 `r->pool`**：

- **小块内存（`size <= pool->max`）**：直接把当前块的 `d.last` 指针按 `NGX_ALIGNMENT` 对齐后往后移一段，几乎就是一次指针加法；**不提供单块释放**，等请求结束调用 `ngx_destroy_pool(pool)` 一次性整块归还。
- **大块内存（`size > pool->max`）**：直接走系统 `malloc`，挂到 `pool->large` 单链表上；必要时可通过 `ngx_pfree()` 提前释放。

### 2.3 脱离框架独立编译的“三步踩坑法”与 Makefile

笔记里详细记录了独立编译 Nginx 组件时一定会遇到的三个经典报错，这里浓缩成一张排错清单：

| 阶段 | 常见报错 | 原因与解法 |
| --- | --- | --- |
| **头文件阶段** | `unknown type name 'ngx_str_t'` / `ngx_fd_t` / `pcre.h not found` | 必须同时引入 `src/core`、`src/event`、`src/os/unix`、`objs`（由 `./configure` 生成的 `ngx_auto_config.h` 在这里） |
| **链接阶段 ①** | `undefined reference to 'ngx_log_error_core'` | `ngx_palloc.o` 内部记录错误日志时会调用它；在测试文件里提供一个空桩函数并用 `(void)arg;` 消除 `-Wextra` 警告 |
| **链接阶段 ②** | `undefined reference to 'ngx_cycle'` | `ngx_string.o` 中引用了全局指针 `extern volatile ngx_cycle_t *ngx_cycle;`；在测试文件里补上定义 `volatile ngx_cycle_t *ngx_cycle = NULL;` |

完整可运行的 `Makefile` 与测试代码位于 `/root/study/middleware/nginx/02-components-and-filter/standalone/`：

```makefile
CC = gcc
CFLAGS = -g -Wall -Wextra
NGX_ROOT = /root/study/middleware/nginx/src/nginx-1.26.2

INCS = -I. \
       -I$(NGX_ROOT)/src/core \
       -I$(NGX_ROOT)/src/event \
       -I$(NGX_ROOT)/src/os/unix \
       -I$(NGX_ROOT)/objs

NGX_OBJS = $(NGX_ROOT)/objs/src/core/ngx_palloc.o \
           $(NGX_ROOT)/objs/src/core/ngx_string.o \
           $(NGX_ROOT)/objs/src/os/unix/ngx_alloc.o

ngx_components_demo: ngx_components_demo.c
	$(CC) $(CFLAGS) $(INCS) $^ $(NGX_OBJS) -o $@
```

在服务器上执行 `make && ./ngx_components_demo`，实测输出如下：

```text
[ngx_str_t] len=10, data=Nginx-Core
[ngx_pool_t] init:  last=0x6398bc29b300, end=0x6398bc29b6b0, free=944 bytes, max=944
[ngx_pool_t] +4B:   ptr=0x6398bc29b300, last=0x6398bc29b304, free=940 bytes (16B aligned)
[ngx_pool_t] +20B:  ptr=0x6398bc29b308, str="hello ngx_pool!", last=0x6398bc29b31c, free=916 bytes
[ngx_pool_t] +2048B (large): ptr=0x6398bc29b6c0, pool->large=0x6398bc29b320
[ngx_pool_t] destroyed cleanly.
```

仔细看这组真实内存地址，能直接验证两个底层细节：
1. 申请 1024 字节内存池，扣除 `sizeof(ngx_pool_t)`（80 字节）后，实际可用小块空间正好是 **944 字节**（`max=944`）。
2. 分配 4 字节后 `last` 走到 `0x...304`；再分配 20 字节时，`ngx_palloc` 自动把起始地址向上对齐到了 `0x...308`（64 位 Linux 下 `NGX_ALIGNMENT = sizeof(unsigned long) = 8` 字节对齐，而内存池头部本身是按 `NGX_POOL_ALIGNMENT = 16` 字节对齐的）。
3. 申请 2048 字节超过 `max=944`，自动走了大块逻辑，挂到了 `pool->large` 链表上。

---

## 三、手写一个 HTTP Filter 过滤器模块

搞懂了状态机和内存池，接下来我们真正写一个编进 Nginx 的 **HTTP Filter 模块**：支持在 `nginx.conf` 里通过 `add_prefix on;` 开关，自动在 `200 OK` 的响应体最前面插入一段自定义注释横幅。

### 3.1 Filter 链表是如何串起来的？

Nginx 中所有响应在发往客户端之前，都会依次穿过两条全局单向链表：
- **响应头过滤链**：`ngx_http_top_header_filter`
- **响应体过滤链**：`ngx_http_top_body_filter`

![Nginx Filter 过滤器链表与 ngx_chain_t 零拷贝拼接](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261229220054676.png)

模块注册采用**头插法**（后注册的模块排在链表最前面，因而最先执行）：

```c
static ngx_int_t
ngx_http_prefix_filter_init(ngx_conf_t *cf)
{
    ngx_http_next_header_filter = ngx_http_top_header_filter;
    ngx_http_top_header_filter  = ngx_http_prefix_header_filter;

    ngx_http_next_body_filter = ngx_http_top_body_filter;
    ngx_http_top_body_filter  = ngx_http_prefix_body_filter;

    return NGX_OK;
}
```

### 3.2 编写 Filter 模块必踩的两个关键坑

1. **必须先在 Header Filter 里修正 `Content-Length`**
   如果原静态文件是 28 字节，你在 Body Filter 里塞进了 73 字节前缀，却没改 `Content-Length`，浏览器收到 28 字节后就会直接截断后续内容！正确做法是在 `ngx_http_prefix_header_filter` 中把 `r->headers_out.content_length_n` 加上前缀长度，并清掉已缓存的 `r->headers_out.content_length` 指针。
2. **Body Filter 可能被多次调用，必须用请求上下文防止重复插入**
   大响应体会分多个 `ngx_chain_t` 批次流过 Body Filter。我们通过 `ngx_http_set_ctx()` 给每个请求挂一个状态标志 `ctx->add_prefix`：Header 阶段设为 `1`，Body 第一次插入前缀后立刻改为 `2`，后续分片直接透传。

### 3.3 核心代码与 `config` 文件

模块源码位于 `/root/study/middleware/nginx/02-components-and-filter/ngx_http_prefix_filter_module/`。

`config` 文件只需 3 行，注意使用 `HTTP_AUX_FILTER_MODULES` 把自定义模块放到辅助过滤链中：

```sh
ngx_addon_name=ngx_http_prefix_filter_module
HTTP_AUX_FILTER_MODULES="$HTTP_AUX_FILTER_MODULES ngx_http_prefix_filter_module"
NGX_ADDON_SRCS="$NGX_ADDON_SRCS $ngx_addon_dir/ngx_http_prefix_filter_module.c"
```

Body Filter 中的零拷贝拼接核心代码非常简洁——完全不需要复制原响应体，只需新建一个 `ngx_chain_t` 节点指向前缀 `ngx_buf_t`，再把 `cl->next = in` 接在原链表前面即可：

```c
static ngx_int_t
ngx_http_prefix_body_filter(ngx_http_request_t *r, ngx_chain_t *in)
{
    ngx_http_prefix_ctx_t *ctx;
    ngx_buf_t             *b;
    ngx_chain_t           *cl;

    ctx = ngx_http_get_module_ctx(r, ngx_http_prefix_filter_module);
    if (ctx == NULL || ctx->add_prefix != 1) {
        return ngx_http_next_body_filter(r, in);
    }

    ctx->add_prefix = 2; /* 确保每个请求只插入一次 */

    b = ngx_create_temp_buf(r->pool, filter_prefix.len);
    if (b == NULL) {
        return NGX_ERROR;
    }
    b->last = ngx_cpymem(b->pos, filter_prefix.data, filter_prefix.len);

    cl = ngx_alloc_chain_link(r->pool);
    if (cl == NULL) {
        return NGX_ERROR;
    }
    cl->buf = b;
    cl->next = in;

    return ngx_http_next_body_filter(r, cl);
}
```

### 3.4 编译与 `curl -i` 实测效果

编译 Nginx 时带上 `--add-module=/root/study/middleware/nginx/02-components-and-filter/ngx_http_prefix_filter_module`，然后在 `nginx-filter.conf` 中对比两个 location：

```nginx
location /raw/ {
    alias /root/study/middleware/nginx/02-components-and-filter/html/;
    add_prefix off;
}
location /filtered/ {
    alias /root/study/middleware/nginx/02-components-and-filter/html/;
    add_prefix on;
}
```

运行 `bash /root/study/middleware/nginx/02-components-and-filter/run_filter_demo.sh`，真实 HTTP 响应对比如下：

```http
# --- add_prefix off ---
HTTP/1.1 200 OK
Server: nginx/1.26.2
Content-Type: text/html
Content-Length: 28

<h1>Original Page Body</h1>

# --- add_prefix on ---
HTTP/1.1 200 OK
Server: nginx/1.26.2
Content-Type: text/html
Content-Length: 101

<!-- [Nginx Filter Module] Injected by ngx_http_prefix_filter_module -->
<h1>Original Page Body</h1>
```

可以看到：`Content-Length` 从 **28 字节精准变成 101 字节**（`28 + 73 = 101`），并且响应体头部成功注入了我们的自定义横幅！

---

## 四、本篇小结

| 核心概念 | 关键结论 |
| --- | --- |
| **11 个 HTTP 阶段** | 从 `POST_READ` 到 `LOG` 形成清晰的状态机；黑白名单应尽可能前置到 `ACCESS` 及之前 |
| **`ngx_str_t`** | `len + data` 结构，二进制安全、$O(1)$ 取长，打印用 `%.*s` |
| **`ngx_pool_t`** | 小块指针前移、不单释放、随请求销毁；大块走 `malloc` 挂 `large` 链表 |
| **独立编译组件** | 引入 `src/core`、`src/os/unix`、`objs`，并补齐 `ngx_log_error_core` 与 `ngx_cycle` 符号 |
| **Filter 模块** | 头插法注册；Header Filter 必须同步更新/清空 `Content-Length`，Body Filter 用 `ngx_chain_t` 零拷贝拼接并用 `ctx` 防重入 |

下一篇我们进入 **Handler 模块实战**：亲手写一个统计客户端 IP 访问次数的 Handler 模块，在 4 个 Worker 进程下亲眼复现“局部变量计数分裂”，再用 Nginx **共享内存 + Slab + 红黑树**彻底解决多进程数据同步问题。
