---
title: 异步调用
description: 用 asyncio 客户端与服务器完成读取，并确定性关闭资源。
comments: false
---

# 异步调用

`AsyncClient` 直接驱动原生异步会话。连接、读写、记录方法使用 `await`，结果结构与同步接口一致。请在正在运行的事件循环中创建并使用客户端。

## 完整 TCP 示例

安装后保存为 `async_read.py`，运行 `python async_read.py`，输出 `5000`。程序使用本机服务器，无需真实设备。

```python
import asyncio

from dlt698 import AsyncClient, AsyncServer, Data, Oad


async def main() -> None:
    frequency = Oad(oi=0x200F, attribute=2)

    async with AsyncServer() as server:
        server.set(frequency, Data.uint16(5000))
        await server.start_tcp("127.0.0.1", 0)

        async with AsyncClient() as client:
            await client.connect_tcp("127.0.0.1", server.local_port)
            result = await client.get(frequency)
            print(result.require_data().as_uint16())


if __name__ == "__main__":
    asyncio.run(main())
```

`server.set(...)` 是本地更新，保持同步调用；`start_tcp()`、`stop()` 和客户端 I/O 使用 `await`。已有同步服务器也可搭配 AsyncClient。完整服务端示例见 [async_server.py](https://github.com/600888/dlt698/blob/main/python/examples/async_server.py)。

## 异步服务器的远端写入和方法

下例用自定义 OAD `FFFF0200` 发布一个可写的 UInt16 值。方法 `FFFF0100` 接收同类型参数，更新设备并返回新值。使用 `async with` 退出时会自动等待 `aclose()`。

```python
from dlt698 import AsyncServer, Data, DataType, Device, Oad, Omd

async def serve(stop_event):
    point = Oad(oi=0xFFFF, attribute=2)
    device = Device()
    device.define_attribute(oad=point, value=Data.uint16(42), writable=True)
    device.define_method(omd=Omd(oi=0xFFFF, method=1), parameter_type=DataType.uint16)

    def on_write(oad, value):
        print("远端写入", oad.oi, value.as_uint16())

    async def on_action(omd, parameter):
        device.set(point, parameter)
        return parameter

    async with AsyncServer(device, on_write=on_write, on_action=on_action) as server:
        await server.start_tcp("127.0.0.1", 6980)
        await stop_event.wait()
```

- 首次发布时指定 `writable=True` 才授予远端写权限。标准属性还须符合目录写权限和设备布局。重复声明会抛出 `Dlt698Error`，后续用 `device.set` 更新且保留权限。数组和结构的一级元素索引从 1 开始。
- SET、SET 列表与 SetThenGet 共用权限和类型校验。每项成功后通知接收请求的服务器。通知不改变 DAR，本地更新和失败写入均不通知。SetThenGet 按协议延时后读取最新值，不等待通知完成。
- `define_method` 接受模式零、编号 1 至 255 的 OMD。可选 `parameter_type` 和 `return_type` 分别约束参数和实际返回的数据。ACTION 列表逐项等待完成，ActionThenGet 在方法完成后开始延时读取。
- `on_action` 返回 `Data` 表示成功并携带数据，返回 `None` 表示成功无数据，整数表示 DAR，也可以返回 `dlt698.service.ActionValue(dar=..., data=...)`。未声明的方法返回 DAR 4，无处理器或模式不支持返回 3，类型不匹配返回 7，回调异常返回 255。
- 两个回调都可以用普通函数或协程。不要同步阻塞事件循环。回调异常由 loop 的异常处理器接收。断连、超时和停服会取消未完成的方法，协程应在清理后继续传播 `CancelledError`。超时不会撤销已发生的业务操作。
- 每台服务器的设备回调队列最多缓存 256 项、1 MiB 编码值，同时运行的回调最多 256 个。过载时丢弃新写入通知，拒绝新方法并返回 DAR 255，可通过 `server.dropped_events` 查看包含诊断事件的累计丢弃数。停服不保证未完成的通知送达。

完整回环示例见 [async_mutations.py](https://github.com/600888/dlt698/blob/main/python/examples/async_mutations.py)。

## 串口与其他操作

下面程序需要真实串口和设备：

```python
import asyncio

from dlt698 import AsyncClient, Oad


async def main() -> None:
    async with AsyncClient() as client:
        await client.open_serial("COM3", 9600)
        value = (await client.get(Oad(oi=0x200F, attribute=2))).require_data()
        print(value.as_uint16())


if __name__ == "__main__":
    asyncio.run(main())
```

完整参数使用 `await client.open_serial_configured(path, serial, link, profile)`；参数与[同步串口示例](./operations.md#串口与超时配置)一致。批量 GET、SET/ACTION、记录也只需在相应调用前加 `await`，结果仍须检查逐项 DAR。查询和结果用法见[常用操作](./operations.md)。

## 超时、取消与关闭

下面片段中的 `client` 已关联：

```python
import asyncio

from dlt698 import DarError, Dlt698Error, Oad

try:
    async with asyncio.timeout(3.0):
        result = await client.get(Oad(oi=0x200F, attribute=2))
        print(result.require_data().as_uint16())
except TimeoutError:
    print("读取超时；重新建立关联后再发起请求")
except DarError as error:
    print("业务拒绝", error.dar)
except Dlt698Error as error:
    print(error.code, error.context)
```

task 取消抛 `asyncio.CancelledError`，应让它向上传播。取消在途请求会取消原生会话，需要重新关联；不会自动重试操作，写入/方法的远端执行结果可能未知。不要对同一 AsyncClient 并发发起事务。

优先使用 `async with`；手动管理时，在事件循环关闭前 `await client.aclose()`。`await client.disconnect()` 释放当前关联并保留客户端供重连；`close()` 强制终止。AsyncServer 用 `await server.stop()` 或退出 `async with` 收尾，仍需遵循设备与连接的生命周期约定。

异步 `on_event` 由所属事件循环分发，客户端回调接收 Completion，服务器回调接收 Event；不要在回调中阻塞事件循环。详细扩展规则见[回调与生命周期约定](https://github.com/600888/dlt698/blob/main/python/feature-gaps.md#回调与生命周期约定)。
