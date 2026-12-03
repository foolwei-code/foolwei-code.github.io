+++
date = '2026-11-26T21:20:09+08:00'
draft = false
title = 'Tcp Programming'
summary = 'a simple tcp server'
+++

# # Tcp Programming-1

```cpp
#include <arpa/inet.h>
#include <iostream>
#include <string>
#include <sys/socket.h>
#include <unistd.h>
const uint16_t ServerPort = 8080;
const uint32_t BufferSize = 1024;
int main() {
  // 1.create socket
  try {
    int listenFd = socket(AF_INET, SOCK_STREAM, 0);
    if (listenFd == -1) {
      throw std::string("socket() failed");
    }
    // 2.bind
    sockaddr_in serverAddr{};
    serverAddr.sin_family = AF_INET;
    serverAddr.sin_port = htons(ServerPort);
    serverAddr.sin_addr.s_addr = htonl(INADDR_ANY);
    int flag = bind(listenFd, (sockaddr *)&serverAddr, sizeof(serverAddr));
    if (flag == -1) {
      throw std::string("bind() failed");
    }
    // 3.listen
    flag = listen(listenFd, 5);
    if (flag == -1) {
      throw std::string("listen() failed");
    }
    // 4.accept
    sockaddr_in clientAddr{};
    socklen_t clientAddrLen = sizeof(clientAddr);
    int connFd = accept(listenFd, (sockaddr *)&clientAddr, &clientAddrLen);
    if (connFd == -1) {
        throw std::string("accept() failed");
    }
    while (true) {
      char buffer[BufferSize]{};
      // 5.read
      ssize_t readSize = read(connFd, buffer, BufferSize);
      if (readSize == -1) {
        throw std::string("read() failed");
      } else if (readSize == 0) {
        break;
      }
      // 6.write
      write(connFd, buffer, readSize);
    }
    // 7.close
    close(connFd);
    close(listenFd);
  } catch (const std::exception &e) {
    std::cerr << e.what() << std::endl;
  } catch (const std::string &e) {
    std::cerr << e << std::endl;
  } catch (...) {
    std::cerr << "Unknown error" << std::endl;
  }
}
```

上述是一个简单的tcp回显服务器的实现，流程是socket->bind->listen->accept->read/write->close

具体测试

![](C:/Users/weixiao/AppData/Roaming/InkMark/images/984b30843a3975e0b65f015bc3da0befa4966f21.png)

可是我们可以做一些很有意思的实验

1. 如果客户端还没有accept,只执行到listen这一步时，客户端可不可以进行连接?

2. 如果说我们对listenFd进行read/write会怎么样?

## 1.如果客户端还没有accept,只执行到listen这一步时，客户端可不可以进行连接?

```cpp
#include <arpa/inet.h>
#include <iostream>
#include <string>
#include <sys/socket.h>
#include <unistd.h>
const uint16_t ServerPort = 8080;
const uint32_t BufferSize = 1024;
int main() {
  // 1.create socket
  try {
    int listenFd = socket(AF_INET, SOCK_STREAM, 0);
    if (listenFd == -1) {
      throw std::string("socket() failed");
    }
    // 2.bind
    sockaddr_in serverAddr{};
    serverAddr.sin_family = AF_INET;
    serverAddr.sin_port = htons(ServerPort);
    serverAddr.sin_addr.s_addr = htonl(INADDR_ANY);
    int flag = bind(listenFd, (sockaddr *)&serverAddr, sizeof(serverAddr));
    if (flag == -1) {
      throw std::string("bind() failed");
    }
    // 3.listen
    flag = listen(listenFd, 5);
    if (flag == -1) {
      throw std::string("listen() failed");
    }
    getchar();
    // 4.accept
    sockaddr_in clientAddr{};
    socklen_t clientAddrLen = sizeof(clientAddr);
    int connFd = accept(listenFd, (sockaddr *)&clientAddr, &clientAddrLen);
    if (connFd == -1) {
      throw std::string("accept() failed");
    }
    while (true) {
      char buffer[BufferSize]{};
      // 5.read
      ssize_t readSize = read(connFd, buffer, BufferSize);
      if (readSize == -1) {
        throw std::string("read() failed");
      } else if (readSize == 0) {
        break;
      }
      // 6.write
      write(connFd, buffer, readSize);
    }
    // 7.close
    close(connFd);
    close(listenFd);
  } catch (const std::exception &e) {
    std::cerr << e.what() << std::endl;
  } catch (const std::string &e) {
    std::cerr << e << std::endl;
  } catch (...) {
    std::cerr << "Unknown error" << std::endl;
  }
}#include <arpa/inet.h>
#include <iostream>
#include <string>
#include <sys/socket.h>
#include <unistd.h>
const uint16_t ServerPort = 8080;
const uint32_t BufferSize = 1024;
int main() {
  // 1.create socket
  try {
    int listenFd = socket(AF_INET, SOCK_STREAM, 0);
    if (listenFd == -1) {
      throw std::string("socket() failed");
    }
    // 2.bind
    sockaddr_in serverAddr{};
    serverAddr.sin_family = AF_INET;
    serverAddr.sin_port = htons(ServerPort);
    serverAddr.sin_addr.s_addr = htonl(INADDR_ANY);
    int flag = bind(listenFd, (sockaddr *)&serverAddr, sizeof(serverAddr));
    if (flag == -1) {
      throw std::string("bind() failed");
    }
    // 3.listen
    flag = listen(listenFd, 5);
    if (flag == -1) {
      throw std::string("listen() failed");
    }
    getchar();
  } catch (const std::exception &e) {
    std::cerr << e.what() << std::endl;
  } catch (const std::string &e) {
    std::cerr << e << std::endl;
  } catch (...) {
    std::cerr << "Unknown error" << std::endl;
  }
}
```

![](C:/Users/weixiao/AppData/Roaming/InkMark/images/3f8059a2a6d5177cbf2db590c27ee3165070b7f3.png)

发现是可以进行连接的并且可以进行发送数据，但服务端接收不到数据

***原因：***
