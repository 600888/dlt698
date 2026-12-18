"""在同一事件循环中验证远端 SET、SetThenGet 和 ACTION。"""

import asyncio

from dlt698 import AsyncClient, AsyncServer, Data, DataType, Device, Oad, Omd
from dlt698.protocol.apdu import SetAttribute, SetThenGet, SetThenGetRequest, SetThenGetResponse


async def main() -> None:
    point = Oad(oi=0xFFFF, attribute=2)
    method = Omd(oi=0xFFFF, method=1)
    device = Device()
    device.define_attribute(oad=point, value=Data.uint16(42), writable=True)
    device.define_method(omd=method, parameter_type=DataType.uint16, return_type=DataType.uint16)
    written: asyncio.Queue[int] = asyncio.Queue()

    def on_write(oad: Oad, value: Data) -> None:
        if oad == point:
            written.put_nowait(value.as_uint16())

    async def on_action(omd: Omd, parameter: Data) -> Data:
        # 这里也可以 await 业务操作。方法完成后将实际值返回给调用方。
        device.set(point, parameter)
        return parameter

    async with AsyncServer(device, on_write=on_write, on_action=on_action) as server:
        await server.start_tcp("127.0.0.1", 0)
        async with AsyncClient() as client:
            await client.connect_tcp("127.0.0.1", server.local_port)
            dar = await client.set(point, Data.uint16(43))
            if dar:
                raise RuntimeError(f"SET DAR={dar}")
            print("SET", await asyncio.wait_for(written.get(), 2))

            update = SetAttribute(attribute=point, value=Data.uint16(44))
            request = SetThenGetRequest(items=[SetThenGet(set=update, read=point)])
            response = (await client.exchange(request)).message
            assert isinstance(response, SetThenGetResponse)
            item = response.items[0]
            assert item.set.dar == 0 and isinstance(item.read.result, Data)
            print("SetThenGet", item.read.result.as_uint16())

            result = await client.action(method, Data.uint16(45))
            assert result.dar == 0 and result.data is not None
            print("ACTION", result.data.as_uint16())


if __name__ == "__main__":
    asyncio.run(main())
