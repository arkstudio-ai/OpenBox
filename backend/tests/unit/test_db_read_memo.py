"""A read memo reads each key once while open, hands out copies, and forgets on write."""
import asyncio

from db.read_memo import ReadMemo, forget, memoized, reading


def _loader(values):
    calls = []

    async def load():
        calls.append(1)
        return {"items": list(values)}
    return calls, load


async def test_without_an_open_memo_every_read_loads():
    calls, load = _loader([1])
    await memoized("k", load)
    await memoized("k", load)
    with reading(None):
        await memoized("k", load)
    assert len(calls) == 3


async def test_an_open_memo_loads_once_and_hands_out_copies():
    calls, load = _loader([1])
    with reading(ReadMemo()):
        first = await memoized("k", load)
        first["items"].append(2)
        assert await memoized("k", load) == {"items": [1]}
    assert len(calls) == 1


async def test_a_write_in_the_task_forgets_the_key():
    calls, load = _loader([1])
    with reading(ReadMemo()):
        await memoized("k", load)
        forget("k")
        await memoized("k", load)
    assert len(calls) == 2


async def test_a_closed_memo_reads_afresh_even_in_a_task_that_inherited_it():
    calls, load = _loader([1])
    memo = ReadMemo()
    started, go = asyncio.Event(), asyncio.Event()

    async def later():
        started.set()
        await go.wait()
        await memoized("k", load)
    with reading(memo):
        await memoized("k", load)
        task = asyncio.create_task(later())
    await started.wait()
    memo.close()
    go.set()
    await task
    assert len(calls) == 2


async def test_the_session_todo_list_is_read_once_inside_a_memo(monkeypatch):
    from session import todo
    from models.message import TodoItem, TodoList
    reads = []
    stored = {"value": TodoList(items=[TodoItem(subject="a")]).model_dump()}

    async def read(key):
        reads.append(key)
        return stored["value"]

    async def write(key, value):
        stored["value"] = value
    monkeypatch.setattr(todo.storage, "read", read)
    monkeypatch.setattr(todo.storage, "write", write)
    monkeypatch.setattr(todo.bus, "publish", lambda *args: None)
    with reading(ReadMemo()):
        assert [t.subject for t in (await todo.get_todo("s1")).items] == ["a"]
        assert [t.subject for t in (await todo.get_todo("s1")).items] == ["a"]
        assert len(reads) == 1
        await todo.save_todo("s1", TodoList(items=[TodoItem(subject="b")]))
        assert [t.subject for t in (await todo.get_todo("s1")).items] == ["b"]
    assert len(reads) == 2
