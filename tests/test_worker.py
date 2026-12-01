import threading

from dbilling.worker.main import Worker


def test_worker_survives_tick_errors_and_stops() -> None:
    calls = 0
    done = threading.Event()
    worker: Worker

    def tick() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("перша помилка")
        if calls >= 3:
            worker.stop()
            done.set()

    worker = Worker(tick=tick, interval_sec=0.01)
    thread = threading.Thread(target=worker.run)
    thread.start()
    assert done.wait(timeout=5)
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert calls == 3
