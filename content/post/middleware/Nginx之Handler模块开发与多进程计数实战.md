+++
date = '2026-12-29T22:15:00+08:00'
draft = false
title = 'Nginx Handler 模块开发实战：从客户端 IP 计数到共享内存红黑树多进程同步'
summary = '对比 Nginx 三大 HTTP 模块（Handler / Filter / Upstream），一步步实现客户端 IP 访问计数 Handler 模块；先在 4 个 Worker 进程下复现进程局部数组 pv_table[256] 的计数分裂，再引入 ngx_shm_zone_t + ngx_slab_pool_t + ngx_rbtree_t + ngx_shmtx_lock 实现跨进程全局精准计数；完整代码与实测脚本位于 /root/study/middleware/nginx/03-handler-count'
weight = 6
+++

## 引子：同一台客户端连刷 8 次页面，为什么计数在 1、2、3 之间来回跳？

在学习 Nginx Handler 模块开发时，最经典的入门实战就是写一个**按客户端 IP 统计访问次数（PV）的模块**。

如果你按照单进程思路，直接定义一个全局静态数组 `pv_table[256]` 来累加计数，在 `worker_processes 1` 时一切正常；可一旦把 `worker_processes` 改成 `4`，同一台机器连续发 8 次请求，你看到的输出会变成这样（来自我们服务器实测）：

```text
[req #1] worker_pid=856441  client=127.0.0.1  count=1
[req #2] worker_pid=856439  client=127.0.0.1  count=1
[req #3] worker_pid=856437  client=127.0.0.1  count=1
[req #4] worker_pid=856441  client=127.0.0.1  count=2
[req #5] worker_pid=856438  client=127.0.0.1  count=1
[req #6] worker_pid=856439  client=127.0.0.1  count=2
[req #7] worker_pid=856439  client=127.0.0.1  count=3
[req #8] worker_pid=856438  client=127.0.0.1  count=2
```

这就是课程笔记（《4.5.3 Nginx Handler 模块实现》）最后留下的核心思考题：**多进程架构下，各个 Worker 进程内存空间相互隔离，普通全局变量根本无法共享**。

本篇将从三大模块对比讲起，带你完整走通 Handler 模块的注册、IP 提取、响应发送，并把**进程局部数组版（`count_local`）**和**共享内存红黑树版（`count_shm`）**同时写进同一个模块里，在 Nginx 1.26.2 + 4 Worker 环境下跑出直观对比。全部代码位于服务器的 `/root/study/middleware/nginx/03-handler-count`。

---

## 一、先分清 Nginx 三大 HTTP 模块

在动手写代码前，用一句话记住 Nginx 中最核心的三类 HTTP 模块（笔记里的“黑线/红线”比喻非常形象）：

![Nginx 三大 HTTP 模块数据流对比](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261229220059023.png)

- **Handler 模块（一黑一红）**：吃进 HTTP 请求，**直接产出响应**（例如静态文件模块、本篇的 IP 访问计数模块）。
- **Filter 模块（两红）**：不直接产出内容，专门**拦截并加工**上游产生的响应头和响应体（如上一篇的横幅注入模块、Gzip 压缩模块）。
- **Upstream 模块（两黑）**：自己也不产出业务内容，而是把请求**异步转发**给后端业务服务器（如 `proxy_pass`、`fastcgi_pass`）。

---

## 二、Handler 模块的生命周期与核心结构体

写一个 Nginx HTTP Handler 模块，其实只需要写好三个核心结构体和两个阶段的函数：

![Handler 模块生命周期与客户端 IP 提取流程](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261229220103465.png)

### 2.1 三大骨架结构体

1. **`ngx_command_t`（指令表）**：告诉 Nginx 你的模块在 `nginx.conf` 里支持哪些指令（例如 `count_local`、`count_shm`），指令能出现在哪个块（`NGX_HTTP_LOC_CONF`），以及解析到该指令时调用哪个 `set` 回调。
2. **`ngx_http_module_t`（HTTP 上下文）**：负责创建和合并 `main / server / location` 三级配置结构体。
3. **`ngx_module_t`（模块总入口）**：把上面两者打包并声明为 `NGX_HTTP_MODULE`，编译时 `./configure` 会自动把它注册到 `objs/ngx_modules.c` 中。

### 2.2 阶段一：配置解析期挂载 Handler

当 Master 进程解析到 `location /count-local { count_local; }` 时，会触发 `ngx_http_count_local_set` 回调。我们只需拿到当前 `location` 对应的核心配置结构体 `ngx_http_core_loc_conf_t`，把它的 `handler` 指针指向我们的处理函数：

```c
static char *
ngx_http_count_local_set(ngx_conf_t *cf, ngx_command_t *cmd, void *conf)
{
    ngx_http_core_loc_conf_t *clcf;
    ngx_memzero(g_local_pv_table, sizeof(g_local_pv_table));

    clcf = ngx_http_conf_get_module_loc_conf(cf, ngx_http_core_module);
    clcf->handler = ngx_http_count_local_handler;
    return NGX_CONF_OK;
}
```

### 2.3 阶段二：请求期提取客户端 IP 并发送响应

当客户端访问 `/count-local` 时，Nginx 会在 `NGX_HTTP_CONTENT_PHASE` 阶段直接调用我们挂载的 Handler，并把请求对象 `ngx_http_request_t *r` 传进来。

**① 如何获取客户端 IP？**
顺着 `r->connection->sockaddr` 就能拿到 TCP 连接对端地址结构体（无需自己再调 `getpeername`）：

```c
struct sockaddr_in *sin = (struct sockaddr_in *) r->connection->sockaddr;
char ip_str[INET_ADDRSTRLEN];
inet_ntop(AF_INET, &sin->sin_addr, ip_str, sizeof(ip_str));
```

> **实战提示**：`r->connection->sockaddr` 拿到的是**直接与 Nginx 建立 TCP 连接的对端 IP**。如果前面还挂了 CDN 或上一级负载均衡，想获取真实终端 IP 需要配合 `ngx_http_realip_module` 解析 `X-Forwarded-For`。

**② 如何正确返回 HTTP 响应？（先发头、再发体）**
Nginx 中发送响应严格分为两步，且**一定不要忘记传指针 `&out` 和设置 `last_buf`**：

```c
static ngx_int_t
ngx_http_count_send_response(ngx_http_request_t *r, u_char *body, size_t len)
{
    ngx_buf_t   *b;
    ngx_chain_t  out;
    ngx_int_t    rc;

    /* 1. 构造并发送响应头 */
    r->headers_out.status = NGX_HTTP_OK;
    ngx_str_set(&r->headers_out.content_type, "text/plain; charset=utf-8");
    r->headers_out.content_length_n = len;

    rc = ngx_http_send_header(r);
    if (rc == NGX_ERROR || rc > NGX_OK || r->header_only) {
        return rc;
    }

    /* 2. 构造 ngx_buf_t 与 ngx_chain_t，经由 Filter 链发送响应体 */
    b = ngx_create_temp_buf(r->pool, len);
    if (b == NULL) {
        return NGX_HTTP_INTERNAL_SERVER_ERROR;
    }
    b->last = ngx_cpymem(b->pos, body, len);
    b->last_buf = (r == r->main) ? 1 : 0;
    b->last_in_chain = 1;

    out.buf = b;
    out.next = NULL;

    return ngx_http_output_filter(r, &out);
}
```

---

## 三、从“局部数组”升级到“共享内存 + 红黑树”

课程笔记第一版用 `pv_table[256]` 演示了核心流程，它有两个明显局限：
1. **哈希冲突**：只取 IPv4 的最后 8 位（`ntohl(s_addr) & 0xff`）当下标，像 `10.0.0.1` 和 `192.168.1.1` 会撞到同一个槽位；
2. **多进程计数分裂**：每个 Worker 各有一份私有 `g_local_pv_table`，互相不可见。

如何写出生产级的多进程一致计数？Nginx 官方内置了整套基础设施——**`ngx_shm_zone_t`（共享内存）+ `ngx_slab_pool_t`（Slab 内存分配器）+ `ngx_rbtree_t`（红黑树）+ `ngx_shmtx_lock`（跨进程互斥锁）**！

![多 Worker 进程计数分裂 vs 共享内存红黑树全局一致](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261229220121614.png)

### 3.1 四步接入共享内存红黑树

1. **在 `http {}` 块声明共享内存区**：通过 `count_shm_zone pv_zone 1m;` 指令调用 `ngx_shared_memory_add(cf, &name, size, &module)`，向 Master 申请 1MB 跨进程共享内存（底层通过 `mmap(MAP_ANON|MAP_SHARED)` 创建，`fork()` 后所有 Worker 映射到同一片物理内存）。
2. **在 `init` 回调中初始化 Slab 与红黑树**：
   ```c
   shpool = (ngx_slab_pool_t *) shm_zone->shm.addr;
   shctx  = ngx_slab_alloc(shpool, sizeof(ngx_shm_pv_shctx_t));
   ngx_rbtree_init(&shctx->rbtree, &shctx->sentinel, ngx_rbtree_insert_value);
   ```
3. **用 32 位完整 IPv4 地址作为红黑树 Key**：`key = (ngx_rbtree_key_t) ntohl(sin->sin_addr.s_addr);`——每个 IPv4 对应唯一无符号整数，**彻底杜绝数组下标碰撞**，查询与插入复杂度均为 $O(\log N)$。
4. **读写临界区加锁保护**：
   ```c
   ngx_shmtx_lock(&shpool->mutex);
   entry = ngx_shm_pv_lookup(&shctx->rbtree, key);
   if (entry == NULL) {
       entry = ngx_slab_alloc_locked(shpool, sizeof(ngx_shm_pv_node_t));
       entry->node.key = key;
       entry->addr = sin->sin_addr;
       entry->count = 1;
       ngx_rbtree_insert(&shctx->rbtree, &entry->node);
   } else {
       entry->count++;
   }
   shctx->total_requests++;
   ngx_shmtx_unlock(&shpool->mutex);
   ```

---

## 四、4 Worker 实战对比验证

在 `/root/study/middleware/nginx/03-handler-count/nginx-handler.conf` 中，我们开启 4 个 Worker 进程并同时暴露两个接口：

```nginx
worker_processes 4;

events {
    worker_connections 512;
}

http {
    count_shm_zone pv_zone 1m;

    server {
        listen 18083 reuseport;
        server_name localhost;

        location /count-local {
            count_local;
        }

        location /count-shm {
            count_shm;
        }
    }
}
```

运行 `bash /root/study/middleware/nginx/03-handler-count/run_handler_demo.sh`，连续对 `/count-local` 和 `/count-shm` 各发 8 次请求，对比一目了然：

```text
--- Test 1: /count-local (4 workers, process-local pv_table[256]) ---
[req #1] [Mode: count_local] worker_pid=856441   client=127.0.0.1  count=1
[req #2] [Mode: count_local] worker_pid=856439   client=127.0.0.1  count=1
[req #3] [Mode: count_local] worker_pid=856437   client=127.0.0.1  count=1
[req #4] [Mode: count_local] worker_pid=856441   client=127.0.0.1  count=2
[req #5] [Mode: count_local] worker_pid=856438   client=127.0.0.1  count=1
[req #6] [Mode: count_local] worker_pid=856439   client=127.0.0.1  count=2
[req #7] [Mode: count_local] worker_pid=856439   client=127.0.0.1  count=3
[req #8] [Mode: count_local] worker_pid=856438   client=127.0.0.1  count=2

--- Test 2: /count-shm (4 workers, shared memory + slab + rbtree) ---
[req #1] [Mode: count_shm] worker_pid=856441  total=1   client=127.0.0.1  count=1
[req #2] [Mode: count_shm] worker_pid=856437  total=2   client=127.0.0.1  count=2
[req #3] [Mode: count_shm] worker_pid=856441  total=3   client=127.0.0.1  count=3
[req #4] [Mode: count_shm] worker_pid=856438  total=4   client=127.0.0.1  count=4
[req #5] [Mode: count_shm] worker_pid=856437  total=5   client=127.0.0.1  count=5
[req #6] [Mode: count_shm] worker_pid=856441  total=6   client=127.0.0.1  count=6
[req #7] [Mode: count_shm] worker_pid=856437  total=7   client=127.0.0.1  count=7
[req #8] [Mode: count_shm] worker_pid=856437  total=8   client=127.0.0.1  count=8
```

即使 8 次请求随机落在了不同 PID 的 Worker（`856441` / `856437` / `856438`）上，`/count-shm` 的计数依然从 **1 严格递增到 8**，没有任何丢数或跳变！

---

## 五、初学者开发 Handler 模块常见编译踩坑

结合课程笔记与实测，写自定义 C 模块时最容易踩的 4 个编译/运行坑：

1. **取地址与箭头混用**：`r->headers_out.content_type` 是结构体值而不是指针，传给 `ngx_str_set()` 必须写 `&r->headers_out.content_type`。
2. **`ngx_http_output_filter` 传参类型**：第二个参数要求 `ngx_chain_t *`，调用时必须传 `&out` 而不是 `out`。
3. **字符串拼接安全**：优先使用 Nginx 内置的 `ngx_snprintf(p, end - p, ...)`，既能自动防止缓冲区溢出，还原生支持 `%P`（PID）、`%ui`（`ngx_uint_t`）、`%V`（`ngx_str_t *`）等 Nginx 专属格式符。
4. **热重载（`reload`）时的共享内存复用**：在 `init_zone(shm_zone, data)` 中判断 `if (data) { shm_zone->data = data; return NGX_OK; }`，即可让 `nginx -s reload` 之后原有统计数据继续保留不丢失。

---

## 六、Nginx 专题系列总结

到这里，三篇 Nginx 实战博客已经完整串起了从**使用 → 原理 → 源码组件 → 过滤器模块 → Handler 与多进程共享内存**的整条路径，所有代码均已在服务器 `/root/study/middleware/nginx` 下编译并实测通过：

```text
/root/study/middleware/nginx/
├── src/nginx-1.26.2/              # Nginx 1.26.2 源码与编译产物
├── install/                       # 编译安装目录（已集成自定义 Filter & Handler 模块）
├── 01-proxy-and-conf/             # 实验室 1：多端口、reuseport、反向代理与 3:1 加权负载均衡
├── 02-components-and-filter/      # 实验室 2：ngx_str_t/ngx_pool_t 独立编译 + Prefix Filter 模块
└── 03-handler-count/              # 实验室 3：IP 计数 Handler 模块（本地数组 vs 共享内存红黑树）
```
