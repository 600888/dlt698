# 更新日志

## 1.1.0

### 托管服务器

- `Device.define_attribute(oad, value, writable=True)` 可显式授权远端写入。支持完整属性、数组和结构的一级元素。标准点位继续校验目录写权限、类型和布局。
- 原生 `AsyncServer` 和 C++ `app::Server` 支持 SET、SET 列表和 SetThenGet。列表逐项返回 DAR。延时读取使用会话定时器，读取到期时的最新值。
- `AsyncServer(on_write=...)` 只通知本服务器成功提交的远端写入。共享设备的其他服务器和本地更新不会重复触发通知。
- `Device.define_method` 可声明模式零的 ACTION 方法，并可限制参数及返回数据的类型。`AsyncServer(on_action=...)` 支持普通调用、列表和 ActionThenGet，方法结果会返回给客户端。
- 两个回调均支持普通函数或协程，在创建服务器的 asyncio 事件循环中执行。C++ 继续负责 I/O、会话、超时和线程回收。断连、超时或停服会取消未完成的方法，迟到结果不会用于新请求。

### 兼容性与升级

已有的 `Device.set`、`Server.set` 和 `AsyncServer.set` 保留原权限。新属性默认只读，原来的 `Device.define` 仍只接受只读声明。要启用远端写入，请在首次发布该属性时使用 `define_attribute`。未注册的方法返回 DAR 4，已注册但没有处理器的方法返回 DAR 3。

参见 [Python 异步写入与方法示例](python/examples/async_mutations.py) 和 [Python 接口说明](python/README.md#异步服务器的远端写入和方法)。
