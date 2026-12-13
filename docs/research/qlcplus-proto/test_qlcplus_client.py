import asyncio

import pytest

from mock_qlcplus import MockFunction, MockQlcPlus, MockWidget
from qlcplus_client import Catalog, QlcPlusClient, QlcProtocolError, parse_id_name_pairs




def make_mock(**kw) -> MockQlcPlus:
    return MockQlcPlus(
        functions={0: MockFunction("Full Gym"), 1: MockFunction("Half Court"),
                   2: MockFunction("Stage Wash"), 3: MockFunction("Color Chase", "Chaser")},
        widgets={10: MockWidget("Master", "Slider", 200)},
        **kw,
    )


async def until(pred, timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


@pytest.fixture
async def env():
    mock = make_mock()
    port = await mock.start()
    client = QlcPlusClient(f"ws://127.0.0.1:{port}/qlcplusWS", heartbeat_interval=0.2,
                           watched_widgets=(10,), widget_poll_interval=0.1,
                           backoff_initial=0.05, backoff_max=0.2, request_timeout=0.5)
    events = []
    client.add_listener(lambda k, d: events.append((k, d)))
    task = asyncio.create_task(client.run())
    await client.wait_connected(3)
    yield mock, client, events
    await client.stop()
    task.cancel()
    await mock.stop()


def test_parse_pairs():
    assert parse_id_name_pairs([]) == {}
    assert parse_id_name_pairs(["0", "A", "5", "B"]) == {0: "A", 5: "B"}
    with pytest.raises(QlcProtocolError):
        parse_id_name_pairs(["0", "A|B", "1"][:1] + ["A", "B"])   # name with '|'
    cat = Catalog({1: "Wash", 2: "wash ", 3: "Chase"})
    assert cat.resolve("Chase") == 3 and cat.resolve("WASH") is None   # ambiguous


async def test_catalog_and_status(env):
    mock, client, _ = env
    assert client.state.functions.resolve("Stage Wash") == 2
    assert client.state.widgets.by_id == {10: "Master"}
    await until(lambda: client.state.widget_values.get(10) == 200)   # via polling


async def test_start_push_and_exclusive(env):
    mock, client, events = env
    group = [0, 1, 2]
    await client.activate_exclusive(0, group)
    await until(lambda: client.state.running == {0})
    await client.activate_exclusive(2, group)
    await until(lambda: client.state.running == {2})
    assert mock.received[-2:] == ["QLC+API|setFunctionStatus|2|1", "QLC+API|setFunctionStatus|0|0"]
    # a tech starts something from the desk -> push reaches us
    await mock.external_set_function(3, True)
    await until(lambda: 3 in client.state.running)


async def test_grand_master_reasserted_after_restart(env):
    mock, client, events = env
    await client.set_grand_master(128)
    await until(lambda: mock.grand_master == 128)
    await mock.restart()
    assert mock.grand_master == 255
    await until(lambda: mock.grand_master == 128, timeout=5)


async def test_restart_with_new_ids(env):
    mock, client, events = env
    await mock.restart(renumber=True)
    await until(lambda: client.state.functions.resolve("Stage Wash") == 102, timeout=5)


async def test_hung_qlc_triggers_reconnect(env):
    mock, client, events = env
    mock.mute = True
    await until(lambda: ("connection", {"connected": False}) in events, timeout=5)
    mock.mute = False
    await until(lambda: client.state.connected, timeout=5)


async def test_auth_and_flavor_413():
    mock = make_mock(credentials=("admin", "s3cret"), flavor="4.13")
    port = await mock.start()
    bad = QlcPlusClient(f"ws://127.0.0.1:{port}/qlcplusWS", username="admin", password="nope",
                        backoff_initial=0.05, backoff_max=0.1)
    t = asyncio.create_task(bad.run())
    await asyncio.sleep(0.3)
    assert not bad.state.connected
    await bad.stop(); t.cancel()
    good = QlcPlusClient(f"ws://127.0.0.1:{port}/qlcplusWS", username="admin", password="s3cret")
    t = asyncio.create_task(good.run())
    await good.wait_connected(3)
    assert await good.get_widget_status(10) == ["200"]       # 4.13 reply has no widget id
    await good.stop(); t.cancel()
    await mock.stop()
