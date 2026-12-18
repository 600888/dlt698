"""原生异步服务器复用、loop 生命周期、取消与资源收尾。"""

import asyncio
import socket
import threading

import pytest

import dlt698 as d
from dlt698 import _native as n


async def eventually(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", list(d.ConnectionProfile.__members__.values()))
async def test_native_async_server_multi_client_profiles_and_restart(profile):
    attribute = d.Oad(oi=0x200F, attribute=2)
    device = d.Device()
    async with d.AsyncServer(device) as server:
        assert isinstance(server._server._native, n.NativeServer)
        assert isinstance(server._runner, n.ServerRunner)
        assert server.device is device
        server.set(attribute, d.Data.uint16(5000))
        await server.start_tcp("127.0.0.1", 0, profile)
        assert server.local_port and server.state == d.ServerState.running

        async def read():
            async with d.AsyncClient() as client:
                await client.connect_tcp("127.0.0.1", server.local_port, profile)
                assert (await client.get(attribute)).require_data().as_uint16() == 5000
                assert await client.set(attribute, d.Data.uint16(7)) == 3

        await asyncio.gather(*(read() for _ in range(3)))
        await eventually(lambda: server.connections == 0)
        await server.stop()
        assert server.state == d.ServerState.stopped and server.local_port == 0
        assert device.get(attribute).as_uint16() == 5000
        await server.start_tcp("127.0.0.1", 0, profile)
        await read()
    await server.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await server.start_tcp("127.0.0.1", 0)


@pytest.mark.asyncio
async def test_async_server_never_creates_python_worker_threads(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Python worker threads must not be created")

    monkeypatch.setattr(asyncio, "to_thread", forbidden)
    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", forbidden)
    monkeypatch.setattr(threading.Thread, "start", forbidden)
    async with d.AsyncServer() as server:
        await server.start_tcp("127.0.0.1", 0)
        async with d.AsyncClient() as client:
            await client.connect_tcp("127.0.0.1", server.local_port)
            assert (await client.get(d.Oad(oi=0xFFFF, attribute=2))).dar == 4
        await server.stop()


@pytest.mark.asyncio
async def test_async_server_start_failure_busy_and_retry():
    async with d.AsyncServer() as server:
        with pytest.raises(d.Dlt698Error):
            await server.start_tcp("invalid-address", 0)
        assert server.state == d.ServerState.stopped
        await server.start_tcp("127.0.0.1", 0)
        port = server.local_port
        with pytest.raises(d.Dlt698Error) as error:
            await server.start_tcp("127.0.0.1", 0)
        assert error.value.code == d.ErrorCode.busy
        assert server.local_port == port
        await server.stop()
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            with pytest.raises(d.Dlt698Error):
                await server.start_tcp("127.0.0.1", occupied.getsockname()[1])
        await server.start_tcp("127.0.0.1", 0)


@pytest.mark.asyncio
async def test_async_server_events_stay_on_loop_and_close_in_callback():
    owner = threading.get_ident()
    calls = []

    def on_event(event):
        assert threading.get_ident() == owner
        calls.append(event)
        server.close()

    server = d.AsyncServer(on_event=on_event)
    try:
        await server.start_tcp("127.0.0.1", 0, d.ConnectionProfile.local_preset)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.local_port)
        try:
            await eventually(lambda: server.connections == 1)
            writer.write(b"\x68\xff\xff\x00")
            await writer.drain()
            await eventually(lambda: bool(calls))
            await server.aclose()
            count = len(calls)
            await asyncio.sleep(0.01)
            assert len(calls) == count
            assert server.state == d.ServerState.stopped and server.connections == 0
            assert await asyncio.wait_for(reader.read(), 2) == b""
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_start_cancellation_cleans_up_late_native_start(monkeypatch):
    server = d.AsyncServer()
    gate = asyncio.Event()
    entered = asyncio.Event()
    original = server._wait_native
    first = True

    async def delayed(operation):
        nonlocal first
        if first:
            first = False
            entered.set()
            await gate.wait()
        await original(operation)

    monkeypatch.setattr(server, "_wait_native", delayed)
    try:
        task = asyncio.create_task(server.start_tcp("127.0.0.1", 0))
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()  # 重复取消不得打断等待原生操作与收尾。
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert server.state == d.ServerState.stopped and server.local_port == 0
        await server.start_tcp("127.0.0.1", 0)
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_aclose_cancellation_does_not_interrupt_cleanup(monkeypatch):
    server = d.AsyncServer()
    await server.start_tcp("127.0.0.1", 0)
    gate = asyncio.Event()
    entered = asyncio.Event()
    original = server._wait_native

    async def delayed(operation):
        entered.set()
        await gate.wait()
        await original(operation)

    monkeypatch.setattr(server, "_wait_native", delayed)
    task = asyncio.create_task(server.aclose())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    await server.aclose()
    assert server.state == d.ServerState.stopped and server.local_port == 0


@pytest.mark.asyncio
async def test_async_serial_start_errors_are_delivered_and_server_can_retry(tmp_path):
    async with d.AsyncServer() as server:
        missing = str(tmp_path / "missing-port")
        with pytest.raises(d.Dlt698Error):
            await server.start_serial(missing)
        with pytest.raises(d.Dlt698Error):
            await server.start_serial_configured(missing, n.SerialOptions(), n.SerialLinkOptions())
        await server.start_tcp("127.0.0.1", 0)


@pytest.mark.asyncio
async def test_native_connection_budget_is_enforced():
    async with d.AsyncServer(options=d.ServerOptions(max_connections=1)) as server:
        await server.start_tcp("127.0.0.1", 0, d.ConnectionProfile.local_preset)
        first_reader, first = await asyncio.open_connection("127.0.0.1", server.local_port)
        try:
            await eventually(lambda: server.connections == 1)
            reader, second = await asyncio.open_connection("127.0.0.1", server.local_port)
            try:
                assert await asyncio.wait_for(reader.read(), 2) == b""
                assert server.connections == 1
            finally:
                second.close()
                await second.wait_closed()
        finally:
            first.close()
            await first.wait_closed()
        await eventually(lambda: server.connections == 0)
        assert await first_reader.read() == b""


@pytest.mark.asyncio
async def test_callback_exception_is_reported_without_stopping_loop():
    observed = asyncio.Event()
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def handler(loop, context):
        assert context["message"] == "dlt698 server callback failed"
        assert isinstance(context["exception"], ValueError)
        observed.set()

    def callback(event):
        raise ValueError("application callback failed")

    loop.set_exception_handler(handler)
    try:
        async with d.AsyncServer(on_event=callback) as server:
            await server.start_tcp("127.0.0.1", 0, d.ConnectionProfile.local_preset)
            async with d.AsyncClient() as client:
                await client.connect_tcp(
                    "127.0.0.1", server.local_port, d.ConnectionProfile.local_preset
                )
                assert (await client.get(d.Oad(oi=0xFFFF, attribute=2))).dar == 4
                await asyncio.wait_for(observed.wait(), 2)
            assert server.state == d.ServerState.running
    finally:
        loop.set_exception_handler(previous)


def test_async_server_rejects_another_loop():
    async def create():
        return d.AsyncServer()

    async def wrong_loop(server):
        with pytest.raises(RuntimeError, match="owner loop"):
            await server.start_tcp("127.0.0.1", 0)

    with asyncio.Runner() as owner, asyncio.Runner() as other:
        server = owner.run(create())
        try:
            other.run(wrong_loop(server))
        finally:
            owner.run(server.aclose())


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [False, True])
async def test_stop_or_close_during_pending_start_does_not_lose_completion(terminal):
    server = d.AsyncServer()
    native = server._runner
    gate = False

    class DelayedPoll:
        def __getattr__(self, name):
            return getattr(native, name)

        def poll(self):
            return native.poll() if gate else None

    server._runner = DelayedPoll()
    try:
        startup = asyncio.create_task(server.start_tcp("127.0.0.1", 0))
        await eventually(lambda: server._pending is not None)
        if terminal:
            server.close()
        else:
            server.request_stop()
        gate = True
        await asyncio.wait_for(startup, 3)
        if terminal:
            await asyncio.wait_for(server.aclose(), 3)
        else:
            await server.stop()
            await server.start_tcp("127.0.0.1", 0)
            await server.stop()
        assert server.state == d.ServerState.stopped and server.local_port == 0
    finally:
        gate = True
        await server.aclose()


@pytest.mark.asyncio
async def test_cancelling_start_while_requested_stop_is_pending_waits_for_native_stop():
    server = d.AsyncServer()
    native = server._runner
    allow_start = False
    allow_stop = False
    stopping = asyncio.Event()

    class DelayedStopPoll:
        def __getattr__(self, name):
            return getattr(native, name)

        def stop(self):
            token = native.stop()
            stopping.set()
            return token

        def poll(self):
            allowed = allow_stop if stopping.is_set() else allow_start
            return native.poll() if allowed else None

    server._runner = DelayedStopPoll()
    try:
        startup = asyncio.create_task(server.start_tcp("127.0.0.1", 0))
        await eventually(lambda: server._pending is not None)
        server.request_stop()
        allow_start = True
        await asyncio.wait_for(stopping.wait(), 3)
        startup.cancel()
        await asyncio.sleep(0)
        assert not startup.done()
        allow_stop = True
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(startup, 3)
        assert server.state == d.ServerState.stopped and server.local_port == 0
        await server.start_tcp("127.0.0.1", 0)
    finally:
        allow_start = allow_stop = True
        await server.aclose()


@pytest.mark.asyncio
async def test_remote_writes_only_after_commit_and_scoped_to_receiving_server():
    point = d.Oad(oi=0xFFFF, attribute=2)
    readonly = d.Oad(oi=0xFFFF, attribute=3)
    element = d.Oad(oi=0xFFFF, attribute=4, index=1)
    device = d.Device()
    device.define_attribute(oad=point, value=d.Data.uint16(42), writable=True)
    device.define_attribute(readonly, d.Data.uint16(11))
    device.define_attribute(
        d.Oad(oi=0xFFFF, attribute=4), d.Data.array([d.Data.uint16(7)]), writable=True
    )
    with pytest.raises(d.Dlt698Error):
        device.define_attribute(readonly, d.Data.uint16(0), writable=True)
    owner = threading.get_ident()
    writes = []
    other = []

    async def on_write(oad, value):
        await asyncio.sleep(0)
        writes.append((oad, value.as_uint16(), threading.get_ident()))

    async with (
        d.AsyncServer(device, on_write=on_write) as server,
        d.AsyncServer(device, on_write=lambda *args: other.append(args)) as second,
        d.AsyncClient() as client,
    ):
        await server.start_tcp("127.0.0.1", 0)
        await second.start_tcp("127.0.0.1", 0)
        await client.connect_tcp("127.0.0.1", server.local_port)
        server.set(point, d.Data.uint16(43))
        assert await client.set(point, d.Data.uint16(44)) == 0
        assert (await client.get(point)).require_data().as_uint16() == 44
        result = await client.set_list(
            [
                n.SetAttribute(attribute=readonly, value=d.Data.uint16(99)),
                n.SetAttribute(attribute=point, value=d.Data.uint32(55)),
                n.SetAttribute(attribute=element, value=d.Data.uint16(8)),
                n.SetAttribute(
                    attribute=d.Oad(oi=0xFFFF, attribute=4, index=2), value=d.Data.uint16(9)
                ),
                n.SetAttribute(attribute=d.Oad(oi=0xFFFF, attribute=0x22), value=d.Data.uint16(9)),
            ]
        )
        assert [item.dar for item in result.attributes] == [3, 7, 0, 8, 3]
        assert device.get(element).as_uint16() == 8
        request = n.SetThenGetRequest(
            items=[
                n.SetThenGet(
                    set=n.SetAttribute(attribute=point, value=d.Data.uint16(45)), read=point
                ),
                n.SetThenGet(
                    set=n.SetAttribute(attribute=readonly, value=d.Data.uint16(0)), read=readonly
                ),
            ]
        )
        response = (await client.exchange(request)).message
        assert [(i.set.dar, i.read.result.as_uint16()) for i in response.items] == [
            (0, 45),
            (3, 11),
        ]
        await eventually(lambda: len(writes) >= 3)
        assert writes == [(point, 44, owner), (element, 8, owner), (point, 45, owner)]
        assert not other
        assert second.device.get(point).as_uint16() == 45
        assert not server.dropped_events


@pytest.mark.asyncio
async def test_action_is_awaited_without_blocking_another_connection():
    point = d.Oad(oi=0xFFFF, attribute=2)
    method = d.Omd(oi=0xFFFF, method=1)
    device = d.Device()
    device.define_method(
        omd=method, parameter_type=d.DataType.uint16, return_type=d.DataType.uint16
    )
    device.define_attribute(point, d.Data.uint16(42))
    calls = []
    entered = asyncio.Event()
    release = asyncio.Event()
    owner = threading.get_ident()

    async def on_action(omd, parameter):
        calls.append((omd, threading.get_ident()))
        entered.set()
        await release.wait()
        device.set(point, parameter)
        return d.Data.uint16(parameter.as_uint16() + 1)

    async with (
        d.AsyncServer(device, on_action=on_action) as server,
        d.AsyncClient() as first,
        d.AsyncClient() as second,
    ):
        await server.start_tcp("127.0.0.1", 0)
        for client in (first, second):
            await client.connect_tcp("127.0.0.1", server.local_port)
        pending = asyncio.create_task(first.action(method, d.Data.uint16(5)))
        await asyncio.wait_for(entered.wait(), 2)
        assert (await second.get(point)).require_data().as_uint16() == 42
        assert not pending.done()
        release.set()
        result = await pending
        assert result.dar == 0 and result.data.as_uint16() == 6
        valid = n.ActionMethod(method=method, parameter=d.Data.uint16(8))
        response = await first.action_list(
            [
                n.ActionMethod(method=d.Omd(oi=0xFFFF, method=2), parameter=d.Data.null()),
                n.ActionMethod(method=method, parameter=d.Data.null()),
                n.ActionMethod(
                    method=d.Omd(oi=0xFFFF, method=1, mode=1), parameter=d.Data.uint16(1)
                ),
                valid,
            ]
        )
        assert [item.dar for item in response.methods] == [4, 7, 3, 0]
        request = n.ActionThenGetRequest(
            items=[
                n.ActionThenGet(
                    action=n.ActionMethod(method=method, parameter=d.Data.uint16(22)), read=point
                )
            ]
        )
        item = (await first.exchange(request)).message.items[0]
        assert item.action.data.as_uint16() == 23
        assert item.read.result.as_uint16() == 22
        assert calls == [(method, owner)] * 3


@pytest.mark.asyncio
async def test_action_refusal_return_types_and_callback_errors():
    method = d.Omd(oi=0xFFFF, method=1)
    device = d.Device()
    device.define_method(method, return_type=d.DataType.uint16)
    async with d.AsyncServer(device) as server, d.AsyncClient() as client:
        await server.start_tcp("127.0.0.1", 0)
        await client.connect_tcp("127.0.0.1", server.local_port)
        assert (await client.action(method, d.Data.null())).dar == 3

    def on_action(omd, parameter):
        if parameter.as_uint16() == 0:
            raise ValueError("method failed")
        return [None, d.Data.uint32(10), 3, n.ActionValue(data=d.Data.uint16(99)), None][
            parameter.as_uint16()
        ]

    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    failures = []
    loop.set_exception_handler(lambda loop, context: failures.append(context["exception"]))
    try:
        async with d.AsyncServer(device, on_action=on_action) as server, d.AsyncClient() as client:
            await server.start_tcp("127.0.0.1", 0)
            await client.connect_tcp("127.0.0.1", server.local_port)
            results = [await client.action(method, d.Data.uint16(i)) for i in range(5)]
            assert [r.dar for r in results] == [255, 7, 3, 0, 0]
            assert results[3].data.as_uint16() == 99 and results[4].data is None
            assert len(failures) == 1 and isinstance(failures[0], ValueError)
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["stop", "close", "request_stop", "disconnect", "timeout"])
async def test_pending_method_is_cancelled_and_never_replayed(end):
    method = d.Omd(oi=0xFFFF, method=1)
    device = d.Device()
    device.define_method(method)
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    calls = []

    async def on_action(omd, value):
        calls.append(omd)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    options = d.ServerOptions(
        protocol=d.SessionOptions(request_timeout=0.3 if end == "timeout" else 5)
    )
    async with (
        d.AsyncServer(device, options, on_action=on_action) as server,
        d.AsyncClient() as client,
    ):
        await server.start_tcp("127.0.0.1", 0)
        await client.connect_tcp("127.0.0.1", server.local_port)
        item = n.ActionMethod(method=method, parameter=d.Data.null())
        pending = asyncio.create_task(client.action_list([item, item]))
        await asyncio.wait_for(entered.wait(), 2)
        if end == "stop":
            await server.stop()
            await server.start_tcp("127.0.0.1", 0)
        elif end == "request_stop":
            server.request_stop()
        elif end == "close":
            await server.aclose()
        elif end == "disconnect":
            await client.aclose()
        await asyncio.wait_for(cancelled.wait(), 2)
        with pytest.raises((d.Dlt698Error, asyncio.CancelledError)):
            await pending
        assert calls == [method]


@pytest.mark.asyncio
async def test_delayed_set_then_get_reads_latest_value_without_blocking_other_clients():
    point = d.Oad(oi=0xFFFF, attribute=2)
    device = d.Device()
    device.define_attribute(point, d.Data.uint16(1), writable=True)
    written = asyncio.Event()
    async with (
        d.AsyncServer(device, on_write=lambda oad, value: written.set()) as server,
        d.AsyncClient() as first,
        d.AsyncClient() as second,
    ):
        await server.start_tcp("127.0.0.1", 0)
        for client in (first, second):
            await client.connect_tcp("127.0.0.1", server.local_port)
        request = n.SetThenGetRequest(
            items=[
                n.SetThenGet(
                    set=n.SetAttribute(attribute=point, value=d.Data.uint16(2)),
                    read=point,
                    delay_seconds=1,
                )
            ]
        )
        pending = asyncio.create_task(first.exchange(request))
        await asyncio.wait_for(written.wait(), 2)
        assert (await second.get(point)).require_data().as_uint16() == 2
        assert not pending.done()
        device.set(point, d.Data.uint16(3))
        result = (await pending).message.items[0]
        assert result.set.dar == 0 and result.read.result.as_uint16() == 3
