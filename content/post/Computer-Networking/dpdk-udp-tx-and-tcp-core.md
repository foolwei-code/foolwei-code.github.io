+++
date = '2026-12-25T17:25:00+08:00'
draft = false
title = 'DPDK 用户态协议栈（二）：手动组包实现 UDP 回显与 TCP 核心机制'
summary = '上篇实现了 DPDK 用户态收包与解析，本篇打通发送链路：用快递退货面单讲清为什么收到的 mbuf 不能原样发回；逐层拆解以太网头（14B）、IPv4 头（20B）、UDP 头（8B）的字段填充、三层长度关系、校验和清零重算与大小端字节序转换；基于服务器 CMake 环境实测双向 UDP 回显程序 ustack_udp_echo；最后引出 TCP 序号、滑动窗口与拥塞控制核心机制'
weight = 19
+++

## 一、摘要与导读

**一句话核心问题**：在用户态协议栈中，收包只是完成了“拆快递”，要想真正把数据**发回对端**，必须手动配置 TX 发送队列、从内存池分配 `rte_mbuf`、交换三层地址（MAC / IP / Port）、逐字节填充各层协议头并重算校验和，最后交给 `rte_eth_tx_burst()` 发出。

### 前置知识

- 已阅读本专栏上一篇 [用户态协议栈与 DPDK 入门](./dpdk-user-space-stack-basics.md)，熟悉 `rte_eal_init`、`rte_mempool`、`rte_mbuf` 与 `rte_eth_rx_burst()`；
- 了解 C 语言结构体指针强转、内存拷贝（`memcpy` / `rte_memcpy`）与基本二进制/十六进制换算。

### 学完本文你会掌握

1. **打通 DPDK 发送链路**：掌握 `rte_eth_tx_queue_setup`、`rte_pktmbuf_alloc`、`rte_eth_tx_burst` 与 `mbuf` 所有权释放规则；
2. **手写完整 UDP 组包函数**：彻底搞懂以太网头（14B）、IPv4 头（20B）、UDP 头（8B）的三层长度计算、字段填充与校验和清零重算；
3. **彻底告别大小端踩坑**：看懂为什么 29 字节不转换会变成 7424，熟练使用 `rte_be_to_cpu_16` / `rte_cpu_to_be_16`；
4. **建立 TCP 核心机制心智模型**：理解序号/确认、滑动窗口流量控制与拥塞控制四阶段，为下一篇手写用户态 TCP 三次握手做好铺垫。

---

## 二、全局视角与类比：为什么不能把收到的包原样发回去？

很多初学者第一次写 DPDK 回显服务时，最直观的想法是：“我刚用 `rte_eth_rx_burst()` 收到一个 `mbuf`，直接把它原样丢进 `rte_eth_tx_burst()` 不就发回去了吗？”

用**快递退货**类比一下就立刻明白了：
- 你收到一个快递，面单上写着：**寄件人 = 客户端，收件人 = 服务端（你自己）**；
- 如果你不换面单直接交给快递员寄出去，快递员看收件人还是你自己，包裹根本回不到客户端手里（对端网卡或协议栈看到目的 MAC / IP 不是自己，会直接丢弃）；
- **正确做法（退货换面单）**：必须把**三层地址的源和目的全部互换**——
  1. **链路层（MAC）**：`tx.src_mac = rx.dst_mac`，`tx.dst_mac = rx.src_mac`；
  2. **网络层（IP）**：`tx.src_ip = rx.dst_ip`，`tx.dst_ip = rx.src_ip`；
  3. **传输层（Port）**：`tx.src_port = rx.dst_port`，`tx.dst_port = rx.src_port`。

![DPDK UDP 回显全链路：三层地址交换与重新组包](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261225172319143.png)

> **看图导读（重点看 2 处）**：
> 1. 左侧 `rx_mbuf` 和右侧 `tx_mbuf` 是两个独立生命周期：`rx_mbuf` 处理完必须由我们手动 `rte_pktmbuf_free()`；而 `tx_mbuf` 一旦被 `rte_eth_tx_burst()` 成功接管（返回值 `>= 1`），**由网卡驱动发送完毕后自动释放**，切勿二次释放（double free）；只有发送失败（返回值 `< 1`）时才需要手动释放；
> 2. 除了互换三层地址，只要修改了 IP 或 UDP 头部内容，就必须**重新计算 IPv4 头部校验和与 UDP 校验和**，否则对端内核协议栈会静默丢包。

---

## 三、核心原理拆解

### 3.1 逐层组包与三层长度字段关系

在 C 语言中，手动构造一个网络数据包本质上就是：**从内存池申请一块连续内存，再用不同协议头的结构体指针按顺序往里填字段**。

一个完整的标准 UDP 以太网帧由 4 段连续内存拼成，**最容易出错的是三层长度字段各自包含的范围**：

| 长度变量/字段 | 计算公式 | 是否含以太网头 | 是否需转大端 |
| --- | --- | --- | --- |
| `mbuf->pkt_len` / `data_len` | `14 + 20 + 8 + payload_len` | 是 | 否（主机序） |
| `ip->total_length` | `20 + 8 + payload_len` | **否** | **是**（`rte_cpu_to_be_16`） |
| `udp->dgram_len` | `8 + payload_len` | **否** | **是**（`rte_cpu_to_be_16`） |

![UDP 完整报文内存布局与三层长度字段关系](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261225172319144.png)

> **看图导读（重点看 3 处）**：
> 1. **指针递增技巧**：`(struct rte_ipv4_hdr *)(eth + 1)` 在 C 语言里会自动跳过 `sizeof(struct rte_ether_hdr)`（14 字节），`(struct rte_udp_hdr *)(ip + 1)` 自动跳过 20 字节无选项 IPv4 头，`(uint8_t *)(udp + 1)` 直接指向应用层 Payload 起点；
> 2. **`mbuf` 长度必须同步设置**：调用 `rte_pktmbuf_alloc(mbuf_pool)` 拿到新 `mbuf` 后，必须把 `mbuf->pkt_len` 和 `mbuf->data_len` 都设为整帧总长度 `total_len`，否则网卡发出去的包长度是 0；
> 3. **收包算纯数据长度**：`udp->dgram_len` 包含 8 字节 UDP 头部，因此提取应用层数据长度时必须先转为主机字节序再减 `sizeof(struct rte_udp_hdr)`。

#### 各协议头关键字段填充要点

1. **以太网头（`struct rte_ether_hdr`，14 字节）**：
   - 使用 `rte_ether_addr_copy()` 或 `rte_memcpy()` 拷贝 6 字节源/目的 MAC；
   - `eth->ether_type = rte_cpu_to_be_16(RTE_ETHER_TYPE_IPV4)`（`0x0800`）。
2. **IPv4 头（`struct rte_ipv4_hdr`，20 字节）**：
   - **`version_ihl = 0x45`**：高 4 位表示版本号 `4`（IPv4），低 4 位表示首部长度 `5`（单位 4 字节，`5 × 4 = 20B`）；
   - **`time_to_live = 64`**：生存时间 TTL，每经过一跳路由减 1（Linux 默认 64，Windows 默认 128）；
   - **`next_proto_id = IPPROTO_UDP`**：上层协议号（`1 = ICMP`，`6 = TCP`，`17 = UDP`）；
   - **`fragment_offset = 0`**：不分片时直接置 0（如需分片，片偏移以 8 字节为单位，配合 16 位 `packet_id` 与 `MF` 标志位完成重组）；
   - **`src_addr` / `dst_addr`**：如果直接复用从收包中取出的 32 位 IP，它本身已是网络字节序，无需再次转换；
   - **校验和清零铁律**：计算校验和前**必须先置 `ip->hdr_checksum = 0`**，再调用 `rte_ipv4_cksum(ip)`。因为校验和算法会把 `hdr_checksum` 字段本身也纳入累加，不清零必然算错。
3. **UDP 头（`struct rte_udp_hdr`，8 字节）**：
   - 填入交换后的 `src_port` / `dst_port` 与大端序 `dgram_len`；
   - 将 Payload 拷贝至 `(uint8_t *)(udp + 1)`；
   - 先置 `udp->dgram_cksum = 0`，再调用 `rte_ipv4_udptcp_cksum(ip, udp)` 计算包含 IPv4 伪首部的完整 UDP 校验和。

### 3.2 大小端（网络字节序）深度拆解

在网络编程里，**大小端没转换是排名第一的隐蔽 Bug**。

- **网络字节序**：统一采用 **大端序（Big-Endian）**——高位字节存在低地址；
- **x86/x86-64 主机字节序**：采用 **小端序（Little-Endian）**——低位字节存在低地址。

看一个最真实的调试现象：假设客户端发来 21 字节数据，加上 8 字节 UDP 头，`dgram_len` 的真实值是 **29 字节（十六进制 `0x001D`）**。它在网络里传输时，低地址字节是 `0x00`，高地址字节是 `0x1D`。如果 x86 CPU 直接按小端读取而不做转换，它会把 `0x1D` 当成高 8 位、`0x00` 当成低 8 位，拼出 **`0x1D00 = 29 × 256 = 7424`**！

![网络字节序（大端）与 x86 主机字节序（小端）图解](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261225172319145.png)

> **看图导读**：遇到打印出的 UDP 长度或端口号莫名其妙变成 `7424`（`0x1D00` → 实际 29）、`6144`（`0x1800` → 实际 24）、`14848`（`0x3A00` → 实际 58）这类整 256 倍数时，第一反应就应该检查是不是漏掉了 `ntohs()` / `rte_be_to_cpu_16()`。

常用转换接口速查（POSIX 与 DPDK 等价对应）：

| 转换方向 | 16 位（端口、长度、EtherType） | 32 位（IPv4 地址、TCP 序号） |
| --- | --- | --- |
| 主机序 → 网络序（发包写字段） | `htons()` / `rte_cpu_to_be_16()` | `htonl()` / `rte_cpu_to_be_32()` |
| 网络序 → 主机序（收包读字段） | `ntohs()` / `rte_be_to_cpu_16()` | `ntohl()` / `rte_be_to_cpu_32()` |

---

## 四、DPDK UDP 回显实战（`/root/study/netWorking-Tutorial/dpdk`）

我们在服务器目录 `/root/study/netWorking-Tutorial/dpdk` 中保留了上一篇的纯收包程序 `ustack.c`，并新增了完整的双向回显程序 `ustack_udp_echo.c`，由同一个 `CMakeLists.txt` 统一构建。

### 4.1 关键改动：相比纯收包多了哪 3 步？

1. **开启 TX 队列**：`rte_eth_dev_configure(port_id, 1, 1, &port_conf_default)`（RX=1, TX=1），并调用 `rte_eth_tx_queue_setup(port_id, 0, TX_RING_SIZE, dev_socket, &txq_conf)`；
2. **新增组包函数**：`ustack_build_udp_mbuf()` 负责 `rte_pktmbuf_alloc` 与设置 `pkt_len`/`data_len`，`ustack_encode_udp_pkt()` 负责逐层填充 Eth/IPv4/UDP 头并计算校验和；
3. **发包与安全释放**：调用 `rte_eth_tx_burst(port_id, 0, &tx_mbuf, 1)`，仅在返回值 `< 1` 时手动释放 `tx_mbuf`。

### 4.2 核心代码（`ustack_udp_echo.c`）

```c
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <signal.h>
#include <stdbool.h>
#include <arpa/inet.h>

#include <rte_eal.h>
#include <rte_ethdev.h>
#include <rte_mbuf.h>
#include <rte_ether.h>
#include <rte_ip.h>
#include <rte_udp.h>
#include <rte_memcpy.h>

#define NUM_MBUFS       4095
#define MBUF_CACHE_SIZE 250
#define RX_RING_SIZE    1024
#define TX_RING_SIZE    1024
#define BURST_SIZE      128

static volatile bool force_quit = false;

static void signal_handler(int signum)
{
    if (signum == SIGINT || signum == SIGTERM) {
        printf("\nSignal %d received, preparing to exit...\n", signum);
        force_quit = true;
    }
}

struct udp_reply_ctx {
    struct rte_ether_addr src_mac;
    struct rte_ether_addr dst_mac;
    rte_be32_t src_ip;
    rte_be32_t dst_ip;
    rte_be16_t src_port;
    rte_be16_t dst_port;
};

/* 逐层封装以太网头(14B) + IPv4头(20B) + UDP头(8B) + Payload */
static void ustack_encode_udp_pkt(uint8_t *msg,
                                  const struct udp_reply_ctx *ctx,
                                  const uint8_t *payload,
                                  uint16_t payload_len)
{
    const uint16_t ip_total_len = sizeof(struct rte_ipv4_hdr) + sizeof(struct rte_udp_hdr) + payload_len;
    const uint16_t udp_dgram_len = sizeof(struct rte_udp_hdr) + payload_len;

    /* 1. 以太网头 (14 字节) */
    struct rte_ether_hdr *eth = (struct rte_ether_hdr *)msg;
    rte_ether_addr_copy(&ctx->src_mac, &eth->src_addr);
    rte_ether_addr_copy(&ctx->dst_mac, &eth->dst_addr);
    eth->ether_type = rte_cpu_to_be_16(RTE_ETHER_TYPE_IPV4);

    /* 2. IPv4 头 (20 字节) */
    struct rte_ipv4_hdr *ip = (struct rte_ipv4_hdr *)(eth + 1);
    memset(ip, 0, sizeof(*ip));
    ip->version_ihl     = 0x45; /* Version=4, IHL=5 (5 * 4 = 20B) */
    ip->type_of_service = 0;
    ip->total_length    = rte_cpu_to_be_16(ip_total_len);
    ip->packet_id       = 0;
    ip->fragment_offset = 0;
    ip->time_to_live    = 64;
    ip->next_proto_id   = IPPROTO_UDP;
    ip->src_addr        = ctx->src_ip;
    ip->dst_addr        = ctx->dst_ip;
    ip->hdr_checksum    = 0;
    ip->hdr_checksum    = rte_ipv4_cksum(ip);

    /* 3. UDP 头 (8 字节) + Payload */
    struct rte_udp_hdr *udp = (struct rte_udp_hdr *)(ip + 1);
    udp->src_port    = ctx->src_port;
    udp->dst_port    = ctx->dst_port;
    udp->dgram_len   = rte_cpu_to_be_16(udp_dgram_len);
    udp->dgram_cksum = 0;

    if (payload_len > 0) {
        rte_memcpy((uint8_t *)(udp + 1), payload, payload_len);
    }

    /* 计算完整 UDP 校验和（包含 IPv4 伪首部） */
    udp->dgram_cksum = rte_ipv4_udptcp_cksum(ip, udp);
}

static struct rte_mbuf *ustack_build_udp_mbuf(struct rte_mempool *mbuf_pool,
                                              const struct udp_reply_ctx *ctx,
                                              const uint8_t *payload,
                                              uint16_t payload_len)
{
    const uint16_t total_len = sizeof(struct rte_ether_hdr)
                             + sizeof(struct rte_ipv4_hdr)
                             + sizeof(struct rte_udp_hdr)
                             + payload_len;

    struct rte_mbuf *mbuf = rte_pktmbuf_alloc(mbuf_pool);
    if (mbuf == NULL) {
        fprintf(stderr, "rte_pktmbuf_alloc failed\n");
        return NULL;
    }

    mbuf->pkt_len  = total_len;
    mbuf->data_len = total_len;

    uint8_t *msg = rte_pktmbuf_mtod(mbuf, uint8_t *);
    ustack_encode_udp_pkt(msg, ctx, payload, payload_len);
    return mbuf;
}

static const struct rte_eth_conf port_conf_default = {
    .rxmode = {
        .mtu = RTE_ETHER_MTU,
    },
};

int main(int argc, char *argv[])
{
    signal(SIGINT, signal_handler);
    signal(SIGTERM, signal_handler);

    int ret = rte_eal_init(argc, argv);
    if (ret < 0) {
        rte_exit(EXIT_FAILURE, "Error with EAL initialization\n");
    }

    if (rte_eth_dev_count_avail() == 0) {
        rte_exit(EXIT_FAILURE, "No available Ethernet ports\n");
    }

    uint16_t port_id = 0;
    struct rte_mempool *mbuf_pool = rte_pktmbuf_pool_create(
        "MBUF_POOL_ECHO", NUM_MBUFS, MBUF_CACHE_SIZE, 0,
        RTE_MBUF_DEFAULT_BUF_SIZE, rte_socket_id()
    );
    if (mbuf_pool == NULL) {
        rte_exit(EXIT_FAILURE, "Cannot create mbuf pool\n");
    }

    struct rte_eth_dev_info dev_info;
    ret = rte_eth_dev_info_get(port_id, &dev_info);
    if (ret != 0) {
        rte_exit(EXIT_FAILURE, "Error getting device info: %d\n", ret);
    }

    /* 同时开启 1 个 RX 队列和 1 个 TX 队列 */
    ret = rte_eth_dev_configure(port_id, 1, 1, &port_conf_default);
    if (ret < 0) {
        rte_exit(EXIT_FAILURE, "Cannot configure device: err=%d\n", ret);
    }

    int dev_socket = rte_eth_dev_socket_id(port_id);
    if (dev_socket < 0) {
        dev_socket = rte_socket_id();
    }

    ret = rte_eth_rx_queue_setup(port_id, 0, RX_RING_SIZE, dev_socket, NULL, mbuf_pool);
    if (ret < 0) {
        rte_exit(EXIT_FAILURE, "rte_eth_rx_queue_setup failed: err=%d\n", ret);
    }

    struct rte_eth_txconf txq_conf = dev_info.default_txconf;
    txq_conf.offloads = port_conf_default.txmode.offloads;
    ret = rte_eth_tx_queue_setup(port_id, 0, TX_RING_SIZE, dev_socket, &txq_conf);
    if (ret < 0) {
        rte_exit(EXIT_FAILURE, "rte_eth_tx_queue_setup failed: err=%d\n", ret);
    }

    ret = rte_eth_dev_start(port_id);
    if (ret < 0) {
        rte_exit(EXIT_FAILURE, "rte_eth_dev_start failed: err=%d\n", ret);
    }
    rte_eth_promiscuous_enable(port_id);

    printf("DPDK UDP Echo started on port %u...\n", port_id);
    fflush(stdout);

    struct rte_mbuf *rx_mbufs[BURST_SIZE];
    while (!force_quit) {
        uint16_t nb_rx = rte_eth_rx_burst(port_id, 0, rx_mbufs, BURST_SIZE);
        if (nb_rx == 0) {
            continue;
        }

        for (uint16_t i = 0; i < nb_rx; i++) {
            struct rte_ether_hdr *eth = rte_pktmbuf_mtod(rx_mbufs[i], struct rte_ether_hdr *);
            if (eth->ether_type != rte_cpu_to_be_16(RTE_ETHER_TYPE_IPV4)) {
                rte_pktmbuf_free(rx_mbufs[i]);
                continue;
            }

            struct rte_ipv4_hdr *ip = rte_pktmbuf_mtod_offset(
                rx_mbufs[i], struct rte_ipv4_hdr *, sizeof(struct rte_ether_hdr)
            );
            if (ip->next_proto_id != IPPROTO_UDP) {
                rte_pktmbuf_free(rx_mbufs[i]);
                continue;
            }

            uint8_t ip_hdr_len = (ip->version_ihl & 0x0f) * 4;
            struct rte_udp_hdr *udp = (struct rte_udp_hdr *)((uint8_t *)ip + ip_hdr_len);

            uint16_t udp_len = rte_be_to_cpu_16(udp->dgram_len);
            if (udp_len < sizeof(struct rte_udp_hdr)) {
                rte_pktmbuf_free(rx_mbufs[i]);
                continue;
            }
            uint16_t payload_len = udp_len - sizeof(struct rte_udp_hdr);
            uint8_t *payload = (uint8_t *)(udp + 1);

            struct udp_reply_ctx ctx;
            rte_ether_addr_copy(&eth->dst_addr, &ctx.src_mac);
            rte_ether_addr_copy(&eth->src_addr, &ctx.dst_mac);
            ctx.src_ip   = ip->dst_addr;
            ctx.dst_ip   = ip->src_addr;
            ctx.src_port = udp->dst_port;
            ctx.dst_port = udp->src_port;

            printf("[RX->TX Echo] %u -> %u | payload_len=%u | data=%.*s\n",
                   rte_be_to_cpu_16(udp->src_port),
                   rte_be_to_cpu_16(udp->dst_port),
                   payload_len, payload_len, (char *)payload);
            fflush(stdout);

            struct rte_mbuf *tx_mbuf = ustack_build_udp_mbuf(mbuf_pool, &ctx, payload, payload_len);
            if (tx_mbuf != NULL) {
                uint16_t nb_tx = rte_eth_tx_burst(port_id, 0, &tx_mbuf, 1);
                if (nb_tx < 1) {
                    rte_pktmbuf_free(tx_mbuf);
                }
            }

            rte_pktmbuf_free(rx_mbufs[i]);
        }
    }

    rte_eth_dev_stop(port_id);
    rte_eth_dev_close(port_id);
    rte_eal_cleanup();
    printf("Port %u closed cleanly.\n", port_id);
    return 0;
}
```

### 4.3 编译与双向回显实测

```bash
cd /root/study/netWorking-Tutorial/dpdk
cmake -S . -B build && cmake --build build -j
./setup_veth.sh

# 终端 1：启动 DPDK UDP 回显服务
./build/ustack_udp_echo -l 0-1 --no-pci --vdev=net_af_packet0,iface=dpdk_veth0

# 终端 2：客户端发送 UDP 并等待接收回显
python3 -c '
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2.0)
s.bind(("192.168.100.2", 12345))
s.sendto(b"hello dpdk udp echo", ("192.168.100.1", 8888))
data, addr = s.recvfrom(2048)
print(f"[Client Recv] from {addr}: {data.decode()}")
s.close()
'
```

服务器实测结果（客户端内核协议栈顺利通过所有头校验并收到回显）：

```text
[Client Recv] from ('192.168.100.1', 8888): hello dpdk udp echo

# 服务端日志：
DPDK UDP Echo started on port 0...
[RX->TX Echo] 12345 -> 8888 | payload_len=19 | data=hello dpdk udp echo
```

---

## 五、从 UDP 走向 TCP：用户态协议栈的核心机制

跑通 UDP 收发后，用户态协议栈的真正挑战才刚刚开始——**UDP 是无连接、发完不管的，而 TCP 必须在用户态自行维护状态机、字节流序号、流量控制与拥塞控制**。

### 5.1 TCP 可靠传输三大基石

在以太网头（14B）+ IPv4 头（20B）之后，TCP 头部固定至少 **20 字节**，其中最关键的三个字段撑起了可靠传输：

1. **序列号（Sequence Number）**：初始值随机（ISN，防止会话劫持），**按字节计数而非按包计数**；
2. **确认号（ACK Number）**：采用**累积确认**——收到 `ACK = N` 表示序号 `N - 1` 及之前的所有字节均已完整到达；接收端通常还会用**延迟确认**（约 200 ms）合并多个 ACK 减少小包开销；
3. **重传机制**：
   - **超时重传（RTO）**：根据 RTT 动态估算超时时间，超时未收到 ACK 则重传；
   - **快速重传**：发送端连续收到 **3 个重复 ACK** 时，不等 RTO 超时立刻重传缺失报文段。

### 5.2 流量控制：滑动窗口（`rwnd`）与两个经典边界问题

初学者最容易把“流量控制”和“拥塞控制”混为一谈，先记住一句核心公式：

$$\text{实际允许发送的窗口} = \min(\text{rwnd},\ \text{cwnd})$$

- **流量控制（`rwnd`，Receive Window）管的是“点对点”**：防止发送方发得太快，把**接收方的接收缓冲区**撑爆；
- **拥塞控制（`cwnd`，Congestion Window）管的是“全局网络”**：防止发送方把**中间路由器与链路**堵死。

#### 1）滑动窗口的 4 个区域与动态滑动过程

可以把双向传输类比成“广州往北京运白切鸡（数据）、北京往广州回运烤鸭（ACK + 剩余仓库容量）”：每车货物按字节编号，北京仓库还剩多少空位，就写在 TCP 头部的 **Window Size（`rwnd`）** 字段里捎带回传。

在**发送方**视角下，整个待发送字节流被三个指针切分成 4 个连续区域：

```text
[   1. 已发且已确认   |  2. 已发未确认(在途)  |  3. 可发但未发  |   4. 禁止发送   ]
                     ^                      ^                ^
                  SND.UNA                SND.NXT       SND.UNA + SND.WND
                     |<---------- 发送窗口 SND.WND ---------->|
```

| 区域 | 含义 | 协议栈动作 |
| --- | --- | --- |
| 1. 已发且已确认 | 序号 `< SND.UNA` | 已经收到对端 ACK，可从发送缓冲区安全释放 |
| 2. 已发未确认（在途） | `SND.UNA ≤ seq < SND.NXT` | 必须保留副本等待 ACK；若超时未确认则触发重传 |
| 3. 可发但未发（可用窗口） | `SND.NXT ≤ seq < SND.UNA + SND.WND` | 只要应用层有数据，可立刻封装发送并右移 `SND.NXT` |
| 4. 禁止发送 | `seq ≥ SND.UNA + SND.WND` | 超出对端承受能力，必须等待窗口向右滑动 |

**走一遍具体滑动过程**（假设初始接收端空闲缓冲 `rwnd = 4000B`）：
1. 发送端连续发出 `seq = 1~1000` 和 `seq = 1001~2000` 两批共 2000B，`SND.NXT` 右移到 `2001`，剩余可用窗口变为 `2000B`；
2. 接收端收到全部 2000B，但接收端应用程序很忙，只从内核/用户态缓冲区 `recv()` 读走了 `1000B`，缓冲区里还压着 `1000B`；
3. 接收端回复 `ACK = 2001, rwnd = 3000`：发送端的 `SND.UNA` 右移到 `2001`（释放前 2000B 缓冲），新的窗口右边界更新为 `2001 + 3000 = 5001`——窗口整体向右**滑动**并动态伸缩。

#### 2）流量控制的两个经典边界问题

1. **零窗口死锁与持续定时器（Zero Window Probe，ZWP）**：
   - **问题**：如果接收端应用彻底卡住，缓冲区被塞满，接收端会回复 `rwnd = 0`，发送端暂停发送。过了一会儿接收端读走了数据，发了一个“窗口更新通知（Window Update, `rwnd = 2000`）”，**但这个通知包在网络中丢了**——此时发送端在等通知、接收端在等数据，双方陷入永久死锁。
   - **解法**：发送端收到 `rwnd = 0` 时启动**持续定时器（Persist Timer）**，超时后主动发送一个 1 字节的**零窗口探测包（ZWP）**，迫使接收端把当前最新的 `rwnd` 重新回报回来，打破死锁。
2. **糊涂窗口综合征（Silly Window Syndrome）**：
   - **问题**：如果接收端每腾出 1~2 字节就立刻通告 `rwnd = 2`，发送端也跟着发“20B IP 头 + 20B TCP 头 + 2B 数据”的极小包，有效吞吐率暴跌到 5% 以下。
   - **解法**：接收端采用**窗口通告抑制**（空闲缓冲达到 `min(MSS, 缓冲区一半)` 前继续通告 `rwnd = 0`）；发送端配合 **Nagle 算法**（尽量攒够一个 MSS 或等前一个在途包被 ACK 后再发下一个小包）。

### 5.3 拥塞控制：四阶段状态转换与现代演进

流量控制只知道对端有多大缓冲，但不知道中间几十台路由器有没有堵车。TCP 拥塞控制通过维护两个核心状态变量——**拥塞窗口 `cwnd`** 和 **慢启动阈值 `ssthresh`**——在没有路由器显式通知的前提下，靠“试探增长 + 丢包回退”动态逼近网络真实带宽。

![TCP 拥塞控制四阶段（cwnd 变化）与滑动窗口](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261225172319146.png)

> **看图导读**：重点对比两种丢包信号的处理差异——收到 **3 个重复 ACK** 说明后续包还能通（轻度拥塞），触发**快重传 + 快恢复**；而 **RTO 超时**说明连重复 ACK 都回不来（严重拥塞），直接将 `cwnd` 打回 1 重新慢启动。

下面以 `MSS = 1`、初始 `cwnd = 1`、初始 `ssthresh = 16` 为例，拆解完整四个阶段：

#### 1）慢启动（Slow Start：起步低、指数增长）
- **规则**：每收到 **1 个新 ACK**，`cwnd += 1`；
- **效果**：第 1 个 RTT 发 1 个包收到 1 个 ACK → `cwnd = 2`；第 2 个 RTT 发 2 个包收到 2 个 ACK → `cwnd = 4`；依次 `1 → 2 → 4 → 8 → 16`，呈**指数级快速探测**；
- **退出条件**：一旦 `cwnd >= ssthresh`（达到 16），立刻进入拥塞避免阶段。

#### 2）拥塞避免（Congestion Avoidance：加性增加，线性试探）
- **规则**：每收到 1 个 ACK，`cwnd += 1 / cwnd`；
- **效果**：每完整经过 **1 个 RTT**，`cwnd` 只增加 **1 个 MSS**（`16 → 17 → 18 → ... → 24`），避免指数暴涨瞬间把路由器队列打爆。

#### 3）轻度拥塞：快速重传 + 快速恢复（3 个重复 ACK）
假设 `cwnd` 涨到 `24` 时，中间某个包丢了，但后面的包依然陆续到达了接收端，接收端连续发回 **3 个相同的重复 ACK**：
- **快速重传（Fast Retransmit）**：发送端不等 RTO 定时器超时，立刻重传缺失的那个报文段；
- **快速恢复（Fast Recovery，TCP Reno）**：
  1. 阈值减半（乘性减少）：`ssthresh = cwnd / 2`（`24 → 12`）；
  2. 设置 `cwnd = ssthresh + 3`（`12 + 3 = 15`，加 3 是因为那 3 个重复 ACK 说明已有 3 个数据包离开网络到达对端缓存）；
  3. 之后每再收到 1 个重复 ACK，`cwnd += 1`（维持管道内数据包流动）；
  4. 当重传包被确认、收到**新数据的 ACK** 后，令 `cwnd = ssthresh`（12），直接回到**拥塞避免**阶段线性增长，避免性能断崖式下跌。

#### 4）严重拥塞：RTO 超时重传
如果连 3 个重复 ACK 都收不到，直接触发了 **RTO（重传超时）**，说明网络已经严重拥堵：
- `ssthresh = cwnd / 2`；
- **`cwnd` 直接重置为 1**，退回**慢启动**阶段重新爬坡。

#### 补充：从传统算法到现代演进（CUBIC 与 BBR）

| 拥塞控制算法 | 判断拥塞的依据 | 核心特点 |
| --- | --- | --- |
| **Reno / NewReno** | 基于丢包（Loss-based） | 经典的 AIMD（加性增、乘性减）模型，上述四阶段即为其标准流程 |
| **CUBIC**（Linux 长期默认） | 基于丢包（Loss-based） | 用三次函数代替线性增长：丢包后先快速逼近上次丢包窗口，接近时放缓试探，更适合高带宽长肥管道（LFN） |
| **BBR**（Google 提出） | 基于带宽与时延模型（Model-based） | 不再等“路由器队列塞满丢包”才降速，而是主动测量瓶颈带宽 `BtlBw` 与最小往返时延 `RTprop`，在跨国/无线等轻微随机丢包链路上吞吐显著高于 CUBIC |

> **落回 DPDK 用户态协议栈设计**：当你准备在 `ustack` 上手写完整 TCP 时，每条连接的控制块（TCB）都需要维护 `snd_una`、`snd_nxt`、`snd_wnd`、`rcv_nxt`、`rcv_wnd`、`cwnd`、`ssthresh` 这些字段，并挂载 RTO 重传定时器、延迟确认定时器与 ZWP 零窗口探测定时器——这就是用户态 TCP 协议栈比 UDP 复杂一个数量级的真正原因。

---

## 六、常见误区与排障清单

| 故障现象 | 常见根因 | 排查与修复方法 |
| --- | --- | --- |
| 发送端能发出去，服务端也能打印，但客户端死活收不到回显 | 未初始化 TX 队列；或 IP/UDP 校验和未清零重算导致对端内核丢包 | 确认 `rte_eth_dev_configure(port_id, 1, 1, ...)` 与 `rte_eth_tx_queue_setup()` 已调用；确保先清零再调 `rte_ipv4_cksum` / `rte_ipv4_udptcp_cksum` |
| 抓包看到回包已发出，但目的地址不对 | 忘记交换三层源/目的地址，或 `rte_memcpy` 拷贝方向写反 | 用 `tcpdump -i dpdk_veth0 -nn -e -v udp` 核对双向 MAC、IP 和端口是否完全对称 |
| 打印出的 UDP 数据长度异常（如 `7424`、`6144`、`14848`） | `udp->dgram_len` 未经 `rte_be_to_cpu_16()` 转主机序，或未减去 8 字节 UDP 头 | 先 `rte_be_to_cpu_16(udp->dgram_len)` 再 `- sizeof(struct rte_udp_hdr)` |
| 跑一段时间后 `rte_pktmbuf_alloc` 返回 `NULL` | 发送失败的 `tx_mbuf` 或过滤丢弃的 `rx_mbuf` 未释放 | 检查所有分支路径释放 `rx_mbuf`；仅在 `rte_eth_tx_burst() < 1` 时释放 `tx_mbuf` |
| 发包程序崩溃或出现 double free | 对 `rte_eth_tx_burst()` 发送成功的 `tx_mbuf` 又手动调用了 `rte_pktmbuf_free()` | 发送成功的 `mbuf` 所有权已移交驱动，不可再释放 |

---

## 七、小结与延伸练习

这一篇我们把 DPDK 用户态协议栈从“只读”升级成了“双向读写”：
- 理解了为什么回包必须互换 **MAC / IP / Port** 三层地址，以及 `mbuf` 在 RX 与 TX 路径上截然不同的内存释放规则；
- 亲手实现了以太网头（14B）+ IPv4 头（20B）+ UDP 头（8B）的零拷贝封装、大小端字节序转换与完整校验和计算，并在 `/root/study/netWorking-Tutorial/dpdk` 中实测跑通了 `ustack_udp_echo`；
- 梳理了 TCP 序号/确认、滑动窗口与拥塞控制四阶段的核心机制。

### 延伸实战作业

基于当前的 `ustack_udp_echo.c`，可以尝试向下一步迈进——**在用户态实现 TCP 三次握手（`LISTEN → SYN_RCVD → ESTABLISHED`）**：
1. 识别 `ip->next_proto_id == IPPROTO_TCP`（6）并解析 `struct rte_tcp_hdr`；
2. 收到客户端 `SYN` 后，生成随机初始序列号（ISN），构造 `SYN + ACK`（确认号为对端 `seq + 1`）并调用 `rte_ipv4_udptcp_cksum()` 计算 TCP 校验和发回；
3. 收到客户端第三次 `ACK` 后，将连接状态推进到 `ESTABLISHED`。
